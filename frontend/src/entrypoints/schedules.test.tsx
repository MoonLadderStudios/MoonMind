import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import handoffs from "../runtime/fixtures/action-submission.json";
import type { BootPayload } from "../boot/parseBootPayload";
import { renderWithClient } from "../utils/test-utils";
import { SchedulesPage } from "./schedules";
import { navigateTo } from "../lib/navigation";

vi.mock("../lib/navigation", () => ({
  navigateTo: vi.fn(),
}));

const mockPayload: BootPayload = {
  page: "schedules",
  apiBase: "/api",
  initialData: {},
};

const detailSchedule = {
  id: "schedule-alpha",
  name: "Nightly detail sweep",
  description: "Keeps the repository current.",
  enabled: true,
  scheduleType: "cron",
  cron: "0 2 * * *",
  timezone: "UTC",
  lastDispatchStatus: "enqueued",
  lastDispatchError: null,
  nextRunAt: "2026-06-25T02:00:00Z",
  lastScheduledFor: "2026-06-24T02:00:00Z",
  scopeType: "personal",
  scopeRef: "user-1",
  target: {
    kind: "queue_task",
    job: {
      payload: {
        repository: "MoonLadderStudios/MoonMind",
      },
    },
  },
  policy: {
    overlap: { mode: "skip" },
    catchup: { mode: "last" },
  },
  temporalScheduleId: "temporal-schedule-alpha",
  version: 1,
  createdAt: "2026-06-20T00:00:00Z",
  updatedAt: "2026-06-24T00:00:00Z",
};

const detailRuns = {
  items: [
    {
      id: "run-1",
      definitionId: "schedule-alpha",
      scheduledFor: "2026-06-24T02:00:00Z",
      trigger: "schedule",
      outcome: "enqueued",
      dispatchAttempts: 1,
      dispatchAfter: null,
      startedAt: "2026-06-24T02:00:02Z",
      temporalWorkflowId: "workflow-from-schedule",
      temporalRunId: "temporal-run-1",
      message: "Started",
      createdAt: "2026-06-24T02:00:01Z",
      updatedAt: "2026-06-24T02:00:02Z",
    },
  ],
};

const detailPayload: BootPayload = {
  page: "schedules",
  apiBase: "/api",
  initialData: {
    dashboardConfig: {
      initialPath: "/schedules/schedule-alpha",
      sources: {
        schedules: {
          list: "/console/schedules?scope=personal",
          detail: "/console/schedules/{definitionId}",
          update: "/console/schedules/{definitionId}",
          runNow: "/console/schedules/{definitionId}/run",
          runs: "/console/schedules/{definitionId}/runs?limit=200",
        },
      },
    },
  },
};

const detailPayloadWithDelete: BootPayload = {
  ...detailPayload,
  initialData: {
    dashboardConfig: {
      initialPath: "/schedules/schedule-alpha",
      sources: {
        schedules: {
          list: "/console/schedules?scope=personal",
          detail: "/console/schedules/{definitionId}",
          update: "/console/schedules/{definitionId}",
          runNow: "/console/schedules/{definitionId}/run",
          runs: "/console/schedules/{definitionId}/runs?limit=200",
          delete: "/console/schedules/{definitionId}",
        },
      },
    },
  },
};

function mockScheduleDetailFetch(fetchSpy: MockInstance, overrides: Record<string, unknown> = {}) {
  const schedule = { ...detailSchedule, ...overrides };
  fetchSpy.mockImplementation(async (input, init) => {
    const url = String(input);
    const method = String(init?.method || "GET").toUpperCase();
    if (url === "/console/schedules/schedule-alpha" && method === "DELETE") {
      return {
        ok: true,
        json: async () => ({}),
      } as Response;
    }
    if (url === "/console/schedules/schedule-alpha" && method === "PATCH") {
      return {
        ok: true,
        json: async () => ({ ...schedule, ...(JSON.parse(String(init?.body || "{}")) as object) }),
      } as Response;
    }
    if (url === "/console/schedules/schedule-alpha/run" && method === "POST") {
      return {
        ok: true,
        json: async () => ({ ...detailRuns.items[0], id: "run-manual", trigger: "manual" }),
      } as Response;
    }
    if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
      return {
        ok: true,
        json: async () => detailRuns,
      } as Response;
    }
    if (url === "/console/schedules" || url.startsWith("/console/schedules?")) {
      return {
        ok: true,
        json: async () => ({ items: [schedule] }),
      } as Response;
    }
    if (url === "/console/schedules/schedule-alpha") {
      return {
        ok: true,
        json: async () => schedule,
      } as Response;
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  });
}

async function enableSetupColumns(...labels: string[]) {
  fireEvent.click(await screen.findByRole('button', { name: 'View options' }));
  const options = screen.getByRole('dialog', { name: 'Schedule view options' });
  for (const label of labels) {
    const checkbox = within(options).getByRole('checkbox', { name: label }) as HTMLInputElement;
    if (!checkbox.checked) fireEvent.click(checkbox);
  }
  fireEvent.click(within(options).getByRole('button', { name: 'Close' }));
}

describe("SchedulesPage", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.localStorage.clear();
    window.history.pushState({}, "Test", "/schedules");
    fetchSpy = vi.spyOn(window, "fetch").mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            id: "schedule-1",
            version: 1,
            name: "Daily repository sweep",
            enabled: true,
            cron: "0 9 * * *",
            timezone: "UTC",
            lastDispatchStatus: "enqueued",
            lastDispatchError: null,
            nextRunAt: "2026-05-31T12:00:00Z",
            lastScheduledFor: "2026-05-30T12:00:00Z",
            updatedAt: "2025-01-15T09:30:00Z",
            scopeType: "personal",
            target: {
              kind: "queue_task",
              job: {
                payload: {
                  repository: "MoonLadderStudios/MoonMind",
                },
              },
            },
            policy: {
              overlap: { mode: "skip" },
              catchup: { mode: "latest" },
            },
          },
          {
            id: "schedule-2",
            version: 1,
            name: "Sparse schedule",
            enabled: false,
            cron: "15 * * * *",
            timezone: "UTC",
            lastDispatchStatus: null,
            lastDispatchError: null,
            nextRunAt: null,
            lastScheduledFor: null,
            target: {},
            policy: {},
          },
          {
            id: "schedule-3",
            version: 1,
            name: "Failing schedule",
            enabled: true,
            cron: "30 4 * * 1",
            timezone: "America/New_York",
            lastDispatchStatus: "dispatch_error",
            lastDispatchError: "Adapter rejected schedule",
            nextRunAt: null,
            lastScheduledFor: null,
            target: {},
            policy: {},
          },
        ],
      }),
    } as Response);
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    vi.mocked(navigateTo).mockReset();
  });

  it("hides optional authored runtime columns until selected and remembers them", async () => {
    fetchSpy.mockResolvedValue({ ok: true, json: async () => ({ items: [{
      ...detailSchedule,
      providerProfile: 'codex-primary',
      target: { kind: 'queue_task', job: { payload: {
        repository: { repository: { name: 'MoonLadderStudios/MoonMind' }, branch: { name: 'main' } },
        task: { runtime: { profileId: 'codex-primary', model: 'gpt-6', effort: 'high' } },
      } } },
    }] }) } as Response);
    const rendered = renderWithClient(<SchedulesPage payload={mockPayload} />);
    const table = await screen.findByRole('table', { name: 'Recurring schedules' });
    await within(table).findByText(detailSchedule.name);
    for (const name of ['Provider Profile', 'Repository', 'Model', 'Effort']) {
      expect(within(table).queryByRole('columnheader', { name: new RegExp(name) })).toBeNull();
    }
    await enableSetupColumns('Provider Profile', 'Repository', 'Model', 'Effort');
    for (const name of ['Provider Profile', 'Repository', 'Model', 'Effort']) {
      expect(within(table).getByRole('columnheader', { name: new RegExp(name) })).toBeTruthy();
    }
    expect(within(table).getByText('MoonLadderStudios/MoonMind')).toBeTruthy();
    expect(within(table).getByText('gpt-6')).toBeTruthy();
    expect(within(table).getByText('high')).toBeTruthy();
    for (const name of ['Target', 'Last Scheduled', 'Dispatch', 'Policy', 'Updated']) {
      expect(within(table).queryByRole('columnheader', { name: new RegExp(name) })).toBeNull();
    }
    expect(screen.queryByRole('button', { name: 'Filters' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Schedule summary' })).toBeNull();
    expect(screen.queryByText('Managed recurring schedules for workflow targets.')).toBeNull();
    expect(screen.queryByRole('link', { name: 'Create recurring schedule' })).toBeNull();
    rendered.unmount();
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    expect(await screen.findByText('codex-primary')).toBeTruthy();
  });

  it("shows a finished result and a newer run from the single list response", async () => {
    fetchSpy.mockResolvedValue({ ok: true, json: async () => ({
      items: [
        { ...detailSchedule, lastResult: {
          available: true, workflowId: 'mm:failed-last', endedAt: '2026-06-24T12:00:00Z',
          state: 'failed', objectiveOutcome: 'failed', newerRunGoing: true,
        } },
        { ...detailSchedule, id: 'empty', name: 'No completed run', lastResult: { available: true } },
        { ...detailSchedule, id: 'unavailable', name: 'Unavailable schedule', lastResult: { available: false } },
      ],
    }) } as Response);
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    const row = await screen.findByRole('row', { name: /Nightly detail sweep/ });
    const link = within(row).getByRole('link', { name: /failed/i });
    expect(link.getAttribute('href')).toBe('/workflows/mm%3Afailed-last?source=temporal');
    expect(within(row).getByText(new Date('2026-06-24T12:00:00Z').toLocaleString())).toBeTruthy();
    expect(within(row).getByText('Running')).toBeTruthy();
    expect(within(screen.getByRole('row', { name: /No completed run/ })).getAllByText('-').length).toBeGreaterThan(0);
    expect(within(screen.getByRole('row', { name: /Unavailable schedule/ })).getByText('Unavailable')).toBeTruthy();
    expect(fetchSpy.mock.calls.filter(([input]) => String(input).includes('/runs'))).toHaveLength(0);
  });

  it("keeps the recurring sidebar compact with state icons and a create action", async () => {
    mockScheduleDetailFetch(fetchSpy);
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    await screen.findByRole('heading', { name: detailSchedule.name });
    const sidebar = screen.getByRole('complementary', { name: 'Recurring schedule navigation' });
    expect(within(sidebar).queryByRole('searchbox')).toBeNull();
    expect(within(sidebar).getByRole('link', { name: 'Create recurring schedule' }).getAttribute('href'))
      .toBe('/workflows/new?scheduleMode=recurring');
    expect(within(sidebar).getByRole('img', { name: 'Active' })).toBeTruthy();
    expect(sidebar.textContent).not.toContain('next');
    expect(within(sidebar).queryByRole('button', { name: /refresh/i })).toBeNull();
    expect(screen.getByText('Schedule', { selector: '.schedules-detail-context' })).toBeTruthy();
  });

  it.each(['initialParameters', 'initial_parameters'])('reads %s without confusing an agent profile with its provider', async (key) => {
    fetchSpy.mockResolvedValue({ ok: true, json: async () => ({ items: [{
      ...detailSchedule,
      providerProfile: 'claude-primary',
      target: { [key]: {
        repository: 'MoonLadderStudios/MoonMind',
        agentProfile: { profileId: 'workflow-agent', providerProfileRef: 'claude-primary' },
        workflow: { runtime: { modelTier: 3, effort: 'medium', tierPreview: { model: 'stale-preview' } } },
      } },
    }] }) } as Response);
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await enableSetupColumns('Provider Profile', 'Repository', 'Model', 'Effort');
    await screen.findByText('claude-primary');
    expect(screen.getByText('Tier 3')).toBeTruthy();
    expect(screen.getByText('medium')).toBeTruthy();
    expect(screen.getByText('MoonLadderStudios/MoonMind')).toBeTruthy();
    expect(screen.queryByText('workflow-agent')).toBeNull();
    expect(screen.queryByText('stale-preview')).toBeNull();
  });

  it.each([
    { profileId: 'admitted-provider' },
    { agentProfileSnapshot: { profileId: 'agent-profile', providerProfileRef: 'admitted-provider' } },
    { profileId: 'admitted-provider', workflow: { runtime: { profileId: 'old-provider', model: 'old-model', effort: 'low' } } },
  ])('shows admitted provider/model/effort without depending on nested runtime: %j', async (parameters) => {
    fetchSpy.mockResolvedValue({ ok: true, json: async () => ({ items: [{
      ...detailSchedule,
      providerProfile: 'admitted-provider',
      target: { initialParameters: {
        ...parameters,
        agentProfile: { profileId: 'agent-profile', version: 1, digest: 'digest' },
        model: 'admitted-model', effort: 'high',
      } },
    }] }) } as Response);
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    const table = await screen.findByRole('table', { name: 'Recurring schedules' });
    await enableSetupColumns('Provider Profile', 'Model', 'Effort');
    expect(await within(table).findByText('admitted-provider')).toBeTruthy();
    expect(within(table).getByText('admitted-model')).toBeTruthy();
    expect(within(table).getByText('high')).toBeTruthy();
    expect(within(table).queryByText('agent-profile')).toBeNull();
    expect(within(table).queryByText('old-provider')).toBeNull();
  });

  it("renders the table loading state without an overview summary", async () => {
    let resolveFetch: (value: Response) => void = () => {};
    fetchSpy.mockReturnValue(new Promise<Response>((resolve) => {
      resolveFetch = resolve;
    }));

    renderWithClient(<SchedulesPage payload={{ ...mockPayload, apiBase: "/loading-api" }} />);

    expect(screen.getByRole("heading", { name: "Recurring Schedules" })).toBeTruthy();
    expect(screen.getByText("Recurring list loading placeholder").closest('[role="status"]')).toBeTruthy();
    expect(screen.queryByTestId("loading-placeholder-metric-strip")).toBeNull();
    expect(screen.getByTestId("loading-placeholder-table")).toBeTruthy();
    resolveFetch({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);
    await waitFor(() => expect(fetchSpy).toHaveBeenCalled());
  });

  it("renders schedule state, repository, and cadence with sparse target fallbacks", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("Daily repository sweep")).not.toBeNull();
    expect(screen.getAllByText("Daily repository sweep")).toHaveLength(1);
    expect(await screen.findByText("Sparse schedule")).not.toBeNull();
    expect(screen.getByText("Failing schedule")).not.toBeNull();
    expect(screen.getAllByText("Active").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Paused")).not.toBeNull();
    expect(screen.getByText("Needs attention")).not.toBeNull();
    await enableSetupColumns("Repository");
    expect(screen.getByText("MoonLadderStudios/MoonMind")).not.toBeNull();
    expect(screen.getByText("Daily at 09:00").getAttribute("title")).toBe("0 9 * * *");
    expect(screen.getByText("Every Monday at 04:30")).not.toBeNull();
    expect(screen.getByText("America/New_York")).not.toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Policy' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Schedule summary' })).toBeNull();
    // Raw definition IDs stay off the list rows.
    expect(screen.queryByText("schedule-1")).toBeNull();
  });

  it("keeps an accessible list title and browser tab without a visible title band", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("Daily repository sweep")).not.toBeNull();
    const headings = screen.getAllByRole("heading", { level: 1 });
    expect(headings).toHaveLength(1);
    expect(headings[0]?.textContent).toBe("Recurring Schedules");
    expect(headings[0]?.hasAttribute("data-recurring-table-title")).toBe(true);
    expect(headings[0]?.className).toBe("sr-only");
    expect(document.title).toBe("Recurring Schedules | MoonMind");
  });

  it("renders mobile configuration cards only at the mobile breakpoint", async () => {
    const originalMatchMedia = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query === "(max-width: 720px)",
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
    fetchSpy.mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            id: "schedule-error",
            version: 1,
            name: "Error carrying schedule",
            enabled: true,
            cron: "0 12 * * *",
            timezone: "UTC",
            lastDispatchStatus: "enqueued",
            lastDispatchError: "  Last adapter failure  ",
            nextRunAt: null,
            lastScheduledFor: null,
            target: {},
            policy: {},
          },
        ],
      }),
    } as Response);

    try {
      renderWithClient(<SchedulesPage payload={mockPayload} />);

      expect(await screen.findByLabelText("Recurring schedule cards")).not.toBeNull();
      const cards = screen.getByLabelText('Recurring schedule cards');
      for (const label of ['Provider Profile', 'Repository', 'Model', 'Effort']) {
        expect(within(cards).queryByText(label)).toBeNull();
      }
      await enableSetupColumns('Provider Profile', 'Repository');
      expect(within(cards).getByText('Provider Profile')).toBeTruthy();
      expect(within(cards).getByText('Repository')).toBeTruthy();
      expect(within(cards).queryByText('Model')).toBeNull();
      expect(within(cards).queryByText('Effort')).toBeNull();
      expect(within(cards).getByText('Last result')).toBeTruthy();
      expect(within(cards).queryByText('Target')).toBeNull();
      expect(within(cards).queryByText('Dispatch')).toBeNull();
    } finally {
      Object.defineProperty(window, "matchMedia", {
        configurable: true,
        writable: true,
        value: originalMatchMedia,
      });
    }
  });

  it("retains safe row actions after removing the Updated column", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("Daily repository sweep")).not.toBeNull();

    expect(screen.queryByRole('columnheader', { name: 'Updated' })).toBeNull();
    expect(screen.getByRole("columnheader", { name: /^Actions/ })).not.toBeNull();
    // One "Run now" action per schedule definition row.
    expect(screen.getAllByRole("button", { name: /^Run .+ now$/ })).toHaveLength(3);
    // Pause for enabled definitions, Resume for the paused one.
    expect(screen.getAllByRole("button", { name: /^Pause / })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: /^Resume / })).toHaveLength(1);

    // Destructive delete stays on detail; it is never surfaced in the list Actions.
    expect(screen.queryByRole("button", { name: /delete/i })).toBeNull();

    // Testing contract item 16: recurring definitions only, no spawned execution content.
    expect(screen.queryByRole("heading", { name: "Steps" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Artifacts" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Logs" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Proposals" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Diagnostics" })).toBeNull();
  });

  it("triggers a safe run-now row action without exposing destructive delete", async () => {
    const listResponse = {
      items: [
        {
          id: "schedule-1",
          version: 1,
          name: "Daily repository sweep",
          enabled: true,
          cron: "0 9 * * *",
          timezone: "UTC",
          lastDispatchStatus: "enqueued",
          lastDispatchError: null,
          nextRunAt: "2026-05-31T12:00:00Z",
          lastScheduledFor: "2026-05-30T12:00:00Z",
          updatedAt: "2025-01-15T09:30:00Z",
          scopeType: "personal",
          target: {},
          policy: {},
        },
      ],
    };
    fetchSpy.mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      if (url === "/api/recurring-workflows/schedule-1/run" && method === "POST") {
        return {
          ok: true,
          json: async () => ({
            id: "run-manual",
            definitionId: "schedule-1",
            scheduledFor: "2025-01-16T09:30:00Z",
            trigger: "manual",
            outcome: "enqueued",
            dispatchAttempts: 1,
            createdAt: "2025-01-16T09:30:00Z",
            updatedAt: "2025-01-16T09:30:00Z",
          }),
        } as Response;
      }
      return { ok: true, json: async () => listResponse } as Response;
    });

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    const runNow = await screen.findByRole("button", {
      name: "Run Daily repository sweep now",
    });

    fireEvent.click(runNow);

    await waitFor(() =>
      expect(
        fetchSpy.mock.calls.some(([url, init]) => {
          const method = String(init?.method || "GET").toUpperCase();
          return (
            String(url) === "/api/recurring-workflows/schedule-1/run" &&
            method === "POST"
          );
        }),
      ).toBe(true),
    );

    // The row action set never includes a delete control.
    expect(screen.queryByRole("button", { name: /delete/i })).toBeNull();
  });

  it.each(['list', 'detail'])('reuses a valid UUID on %s HTTP-origin retries', async (page) => {
    const originalUUID = Object.getOwnPropertyDescriptor(crypto, 'randomUUID');
    Object.defineProperty(crypto, 'randomUUID', { configurable: true, value: undefined });
    try {
      const keys: string[] = [];
      fetchSpy.mockImplementation(async (input, init) => {
        const url = String(input);
        if (init?.method === 'POST') {
          keys.push((init.headers as Record<string, string>)['Idempotency-Key']!);
          if (keys.length === 1) throw new Error('response lost');
          return { ok: true, json: async () => detailRuns.items[0] } as Response;
        }
        return { ok: true, json: async () => url.includes('/runs') ? detailRuns
          : url.startsWith('/console/schedules/schedule-alpha') ? detailSchedule
            : { items: [detailSchedule] } } as Response;
      });
      renderWithClient(<SchedulesPage payload={page === 'detail' ? detailPayload : mockPayload} />);
      const button = await screen.findByRole('button', { name: page === 'detail' ? 'Run now' : 'Run Nightly detail sweep now' });
      fireEvent.click(button);
      await waitFor(() => expect(page === 'detail' ? screen.queryByText('response lost') : button.getAttribute('title')).toBeTruthy());
      fireEvent.click(button);
      await waitFor(() => expect(keys).toHaveLength(2));
      expect(keys[0]).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
      expect(keys[1]).toBe(keys[0]);
    } finally {
      if (originalUUID) Object.defineProperty(crypto, 'randomUUID', originalUUID);
      else Reflect.deleteProperty(crypto, 'randomUUID');
    }
  });

  it('polls a pending row request until its durable execution is observed', async () => {
    const pending = { ...detailRuns.items[0], id: 'pending-row', trigger: 'manual',
      outcome: 'pending_dispatch', temporalWorkflowId: null, temporalRunId: null };
    let observations = 0;
    fetchSpy.mockImplementation(async (input, init) => {
      if (init?.method === 'POST') return { ok: true, json: async () => pending } as Response;
      if (String(input).includes('/runs')) {
        observations += 1;
        return { ok: true, json: async () => ({ items: [observations === 1 ? pending
          : { ...pending, outcome: 'enqueued', temporalWorkflowId: 'observed-row', temporalRunId: 'exact-run' }] }) } as Response;
      }
      return { ok: true, json: async () => ({ items: [detailSchedule] }) } as Response;
    });
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Run Nightly detail sweep now' }));
    await screen.findByRole('link', { name: 'Waiting for execution evidence' });
    const link = await screen.findByRole('link', { name: 'Execution started' }, { timeout: 7000 });
    expect(observations).toBe(2);
    expect(link.getAttribute('href')).toBe('/workflows/observed-row?source=temporal');
  }, 10000);

  it("surfaces a failed run-now row action as a button tooltip", async () => {
    const listResponse = {
      items: [
        {
          id: "schedule-1",
          version: 1,
          name: "Daily repository sweep",
          enabled: true,
          cron: "0 9 * * *",
          timezone: "UTC",
          lastDispatchStatus: "enqueued",
          lastDispatchError: null,
          nextRunAt: "2026-05-31T12:00:00Z",
          lastScheduledFor: "2026-05-30T12:00:00Z",
          updatedAt: "2025-01-15T09:30:00Z",
          scopeType: "personal",
          target: {},
          policy: {},
        },
      ],
    };
    fetchSpy.mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      if (url === "/api/recurring-workflows/schedule-1/run" && method === "POST") {
        return new Response(
          JSON.stringify({ detail: "You lost permission to run this schedule." }),
          { status: 403, statusText: "Forbidden", headers: { "Content-Type": "application/json" } },
        );
      }
      return { ok: true, json: async () => listResponse } as Response;
    });

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    const runNow = await screen.findByRole("button", {
      name: "Run Daily repository sweep now",
    });

    fireEvent.click(runNow);

    await waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Run Daily repository sweep now" })
          .getAttribute("title"),
      ).toBe("You lost permission to run this schedule."),
    );
  });

  it("surfaces a failed pause row action as a button tooltip", async () => {
    const listResponse = {
      items: [
        {
          id: "schedule-1",
          version: 1,
          name: "Daily repository sweep",
          enabled: true,
          cron: "0 9 * * *",
          timezone: "UTC",
          lastDispatchStatus: "enqueued",
          lastDispatchError: null,
          nextRunAt: "2026-05-31T12:00:00Z",
          lastScheduledFor: "2026-05-30T12:00:00Z",
          updatedAt: "2025-01-15T09:30:00Z",
          scopeType: "personal",
          target: {},
          policy: {},
        },
      ],
    };
    fetchSpy.mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      if (url === "/api/recurring-workflows/schedule-1" && method === "PATCH") {
        return new Response(
          JSON.stringify({ detail: "Adapter rejected the pause request." }),
          { status: 500, statusText: "Internal Server Error", headers: { "Content-Type": "application/json" } },
        );
      }
      return { ok: true, json: async () => listResponse } as Response;
    });

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    const pause = await screen.findByRole("button", {
      name: "Pause Daily repository sweep",
    });

    fireEvent.click(pause);

    await waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Pause Daily repository sweep" })
          .getAttribute("title"),
      ).toBe("Adapter rejected the pause request."),
    );
  });

  it("routes creation to the workflow create page without local mutations", async () => {
    mockScheduleDetailFetch(fetchSpy);
    renderWithClient(<SchedulesPage payload={detailPayload} />);

    const createLink = await screen.findByRole("link", {
      name: "Create recurring schedule",
    });
    expect(createLink.getAttribute("href")).toBe(
      "/workflows/new?scheduleMode=recurring",
    );
    expect(screen.queryByRole("button", { name: "Create Schedule" })).toBeNull();
    expect(screen.queryByText("Edit")).toBeNull();
    expect(screen.queryByText("Schedule (Cron)")).toBeNull();

    await waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    const mutationCalls = fetchSpy.mock.calls.filter(([, init]) => {
      const method = String(init?.method || "GET").toUpperCase();
      return method === "POST" || method === "PUT";
    });
    expect(mutationCalls).toEqual([]);
    expect(
      fetchSpy.mock.calls.some(
        ([url]) => String(url) === "/console/schedules" || String(url).startsWith("/console/schedules?"),
      ),
    ).toBe(true);
    // The account-era scope partition is never sent, even though the schedule
    // rows still carry provenance scope fields.
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url).includes("scope=personal")),
    ).toBe(false);
  });

  it("shows an empty state without adding local create controls", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("No recurring schedules yet. Create one from the workflow page.")).not.toBeNull();
    expect(screen.queryByRole("region", { name: "Schedule summary" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Create Schedule" })).toBeNull();
  });

  it("shows a filtered-empty state when the configured list query has active filters", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(
      <SchedulesPage
        payload={{
          page: "schedules",
          apiBase: "/api",
          initialData: {
            dashboardConfig: {
              sources: {
                schedules: {
                  list: "/console/schedules?scope=personal&state=paused",
                },
              },
            },
          },
        }}
      />,
    );

    expect(await screen.findByText("No recurring schedules match the current filters.")).not.toBeNull();
    expect(screen.queryByText("No recurring schedules yet. Create one from the workflow page.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Create recurring schedule" })).toBeNull();
    // Stale account-era scope partitions are dropped while real filters survive.
    expect(fetchSpy.mock.calls[0]?.[0]).toBe(
      "/console/schedules?state=paused",
    );
  });

  it("detects snake_case schedule list filter keys in configured list queries", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(
      <SchedulesPage
        payload={{
          page: "schedules",
          apiBase: "/api",
          initialData: {
            dashboardConfig: {
              sources: {
                schedules: {
                  list: "/console/schedules?scope=personal&last_scheduled_for=2026-07-09",
                },
              },
            },
          },
        }}
      />,
    );

    expect(await screen.findByText("No recurring schedules match the current filters.")).not.toBeNull();
    expect(screen.queryByText("No recurring schedules yet. Create one from the workflow page.")).toBeNull();
    expect(fetchSpy.mock.calls[0]?.[0]).toBe(
      "/console/schedules?last_scheduled_for=2026-07-09",
    );
  });

  it("uses a non-disclosing table-level access message for forbidden schedule lists", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: false,
      status: 403,
      statusText: "Forbidden",
      json: async () => ({
        detail: "Forbidden for Daily repository sweep and schedule-alpha",
      }),
    } as Response);

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("You do not have access to recurring schedules.")).not.toBeNull();
    expect(screen.queryByText(/Daily repository sweep/)).toBeNull();
    expect(screen.queryByText(/schedule-alpha/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Create recurring schedule" })).toBeNull();
  });

  it("honors dashboard schedule list sources from the boot payload", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(
      <SchedulesPage
        payload={{
          page: "schedules",
          apiBase: "/tenant/api",
          initialData: {
            dashboardConfig: {
              sources: {
                schedules: {
                  list: "/console/schedules?scope=personal",
                },
              },
            },
          },
        }}
      />,
    );

    expect(await screen.findByText("No recurring schedules yet. Create one from the workflow page.")).not.toBeNull();
    expect(fetchSpy.mock.calls[0]?.[0]).toBe("/console/schedules?limit=50&sort=updatedAt&sortDir=desc");
  });

  it("uses apiBase for the default schedule list endpoint", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(
      <SchedulesPage
        payload={{
          page: "schedules",
          apiBase: "/tenant/api",
          initialData: {},
        }}
      />,
    );

    expect(await screen.findByText("No recurring schedules yet. Create one from the workflow page.")).not.toBeNull();
    expect(fetchSpy.mock.calls[0]?.[0]).toBe("/tenant/api/recurring-workflows?limit=50&sort=updatedAt&sortDir=desc");
  });

  it("renders recurring filters, chips, safe URL state, and resets pagination on filter changes", async () => {
    window.history.pushState({}, "Test", "/schedules?cursor=opaque-cursor&unsafe=1&targetPayload=%7B%7D&prompt=secret&limit=25");
    fetchSpy.mockResolvedValue({
      ok: true,
      json: async () => ({ items: [], count: 0 }),
    } as Response);

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("No recurring schedules yet. Create one from the workflow page.")).not.toBeNull();
    expect(String(fetchSpy.mock.calls[0]?.[0])).toContain("cursor=opaque-cursor");

    fireEvent.click(screen.getByRole("button", { name: "Schedule filter. No filter applied." }));
    fireEvent.change(screen.getByLabelText("Schedule filter value"), {
      target: { value: "nightly" },
    });

    await waitFor(() => {
      const latest = String(fetchSpy.mock.calls.at(-1)?.[0]);
      expect(latest).toContain("schedule=nightly");
      expect(latest).not.toContain("cursor=opaque-cursor");
    });
    expect(screen.getAllByRole("button", { name: "Schedule filter: nightly" }).length).toBeGreaterThanOrEqual(1);
    // The URL is written through the router (navigateTo replace), so the shell
    // sees the same location as the address bar.
    await waitFor(() => {
      const [writtenUrl, options] = vi.mocked(navigateTo).mock.calls.at(-1) ?? [];
      expect(options).toEqual({ replace: true });
      expect(String(writtenUrl)).toMatch(/^\/schedules\?/);
      expect(String(writtenUrl)).toContain("schedule=nightly");
      expect(String(writtenUrl)).not.toContain("unsafe=");
      expect(String(writtenUrl)).not.toContain("targetPayload=");
      expect(String(writtenUrl)).not.toContain("prompt=");
    });
  });

  it("opens mobile filters from an initially unfiltered list and can reopen after closing", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await screen.findByText('Daily repository sweep');
    const opener = screen.getByRole('button', { name: 'Filter recurring schedules' });
    fireEvent.click(opener);
    expect(screen.getByRole('dialog', { name: 'Recurring filters' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Close filters' }));
    expect(screen.queryByRole('dialog', { name: 'Recurring filters' })).toBeNull();
    fireEvent.click(opener);
    expect(screen.getByRole('dialog', { name: 'Recurring filters' })).toBeTruthy();
  });

  it("keeps column filters without a standalone Filters button", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await screen.findByText('Daily repository sweep');
    expect(screen.queryByRole('button', { name: 'Filters' })).toBeNull();
    await enableSetupColumns('Repository');
    fireEvent.click(screen.getByRole('button', { name: 'Repository filter. No filter applied.' }));
    expect(screen.getByRole('dialog', { name: 'Repository filter' })).toBeTruthy();
  });

  it("uses opaque cursor paging and resets the cursor on page-size changes", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      return {
        ok: true,
        json: async () => ({
          items: url.includes("cursor=cursor-2") ? [] : [
            {
              id: "schedule-page-1",
              version: 1,
              name: "Page one schedule",
              enabled: true,
              cron: "0 9 * * *",
              timezone: "UTC",
              lastDispatchStatus: null,
              lastDispatchError: null,
              nextRunAt: null,
              lastScheduledFor: null,
              target: {},
              policy: {},
            },
          ],
          count: 2,
          nextPageToken: url.includes("cursor=cursor-2") ? null : "cursor-2",
        }),
      } as Response;
    });

    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("Page one schedule")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => {
      expect(String(fetchSpy.mock.calls.at(-1)?.[0])).toContain("cursor=cursor-2");
    });

    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "20" } });

    await waitFor(() => {
      const latest = String(fetchSpy.mock.calls.at(-1)?.[0]);
      expect(latest).toContain("limit=20");
      expect(latest).not.toContain("cursor=cursor-2");
    });
  });

  it("requests server-authoritative sorting instead of current-page sorting", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);

    expect(await screen.findByText("Daily repository sweep")).not.toBeNull();
    const nextRun = screen.getByRole("button", { name: "Next Run. Server sorted not active." });
    expect(nextRun.closest('th')?.getAttribute('aria-sort')).toBe('none');
    fireEvent.click(nextRun);
    expect(nextRun.closest('th')?.getAttribute('aria-sort')).toBe('ascending');

    await waitFor(() => {
      const latest = String(fetchSpy.mock.calls.at(-1)?.[0]);
      expect(latest).toContain("sort=nextRunAt");
      expect(latest).toContain("sortDir=asc");
    });
    expect(screen.queryByText(/server-authoritative/)).toBeNull();
    expect(document.querySelector('[title*="server-authoritative"]')).toBeNull();
  });

  it("filters by the Provider Profile column and keeps it in the URL", async () => {
    window.history.pushState({}, "Test", "/schedules?cursor=opaque-cursor");
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await screen.findByText("Daily repository sweep");

    await enableSetupColumns('Provider Profile');
    fireEvent.click(screen.getByRole("button", { name: "Provider Profile filter. No filter applied." }));
    fireEvent.change(screen.getByLabelText("Provider Profile filter value"), { target: { value: "claude" } });

    await waitFor(() => {
      const latest = String(fetchSpy.mock.calls.at(-1)?.[0]);
      expect(latest).toContain("providerProfile=claude");
      expect(latest).not.toContain("cursor=");
    });
    await waitFor(() => {
      expect(String(vi.mocked(navigateTo).mock.calls.at(-1)?.[0])).toContain("providerProfile=claude");
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove Provider Profile filter" }));
    await waitFor(() => {
      expect(String(vi.mocked(navigateTo).mock.calls.at(-1)?.[0])).not.toContain("providerProfile");
    });
  });

  it("sorts by the Provider Profile column through the server", async () => {
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await screen.findByText("Daily repository sweep");
    await enableSetupColumns('Provider Profile');
    const sort = screen.getByRole("button", { name: "Provider Profile. Server sorted not active." });
    const header = sort.closest("th");
    expect(header?.getAttribute("aria-sort")).toBe("none");

    for (const [direction, announced] of [["asc", "ascending"], ["desc", "descending"]]) {
      fireEvent.click(sort);
      expect(header?.getAttribute("aria-sort")).toBe(announced);
      await waitFor(() => {
        expect(String(fetchSpy.mock.calls.at(-1)?.[0])).toContain(`sort=providerProfile&sortDir=${direction}`);
      });
    }
  });

  it("restores a Provider Profile filter and sort from a shared URL", async () => {
    window.history.pushState({}, "Test", "/schedules?sort=providerProfile&sortDir=asc&providerProfile=claude");
    renderWithClient(<SchedulesPage payload={mockPayload} />);
    await screen.findByText("Daily repository sweep");

    expect(String(fetchSpy.mock.calls[0]?.[0])).toContain("sort=providerProfile&sortDir=asc&providerProfile=claude");
    expect(screen.getAllByRole("button", { name: "Provider Profile filter: claude" }).length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getByRole("button", { name: "Filter recurring schedules" }));
    expect((screen.getByRole("textbox", { name: "Provider Profile filter value" }) as HTMLInputElement).value).toBe("claude");
  });

  it.each(["asc", "desc"])(
    "keeps a shared updatedAt %s order across two cursors and a filter",
    async (direction) => {
      // MoonLadderStudios/MoonMind#5745: the server orders and pages; the
      // table keeps its requested direction and renders rows as returned.
      const firstPage = { names: ["Updated order 1", "Updated order 2"], next: "cursor-2" };
      const pages: Record<string, { names: string[]; next: string | null }> = {
        "": firstPage,
        "cursor-2": { names: ["Updated order 3", "Updated order 4"], next: "cursor-3" },
        "cursor-3": { names: ["Updated order 5"], next: null },
      };
      fetchSpy.mockImplementation(async (input) => {
        const query = new URLSearchParams(String(input).split("?")[1] || "");
        const page = pages[query.get("cursor") || ""] || firstPage;
        const names = query.get("schedule") ? [...page.names].reverse() : page.names;
        return {
          ok: true,
          json: async () => ({
            items: names.map((name) => ({
              id: name.replaceAll(" ", "-"),
              version: 1,
              name,
              enabled: true,
              cron: "0 9 * * *",
              timezone: "UTC",
              lastDispatchStatus: null,
              lastDispatchError: null,
              nextRunAt: null,
              lastScheduledFor: null,
              updatedAt: "2026-06-20T09:00:00Z",
              target: {},
              policy: {},
            })),
            count: 5,
            nextPageToken: page.next,
          }),
        } as Response;
      });
      const shownNames = () => screen.getAllByText(/^Updated order \d$/).map((cell) => cell.textContent);
      const latestQuery = () => new URLSearchParams(String(fetchSpy.mock.calls.at(-1)?.[0]).split("?")[1]);

      window.history.pushState({}, "Test", `/schedules?sort=updatedAt&sortDir=${direction}`);
      renderWithClient(<SchedulesPage payload={mockPayload} />);

      await screen.findByText("Updated order 1");
      expect(shownNames()).toEqual(["Updated order 1", "Updated order 2"]);
      expect(latestQuery().get("sort")).toBe("updatedAt");
      expect(latestQuery().get("sortDir")).toBe(direction);

      for (const [cursor, names] of [
        ["cursor-2", ["Updated order 3", "Updated order 4"]],
        ["cursor-3", ["Updated order 5"]],
      ] as const) {
        fireEvent.click(screen.getByRole("button", { name: "Next" }));
        await screen.findByText(names[0]);
        expect(shownNames()).toEqual(names);
        expect(latestQuery().get("cursor")).toBe(cursor);
        expect(latestQuery().get("sort")).toBe("updatedAt");
        expect(latestQuery().get("sortDir")).toBe(direction);
      }

      fireEvent.click(screen.getByRole("button", { name: "Schedule filter. No filter applied." }));
      fireEvent.change(screen.getByLabelText("Schedule filter value"), { target: { value: "Updated order" } });
      await waitFor(() => expect(latestQuery().get("schedule")).toBe("Updated order"));
      expect(latestQuery().get("cursor")).toBeNull();
      expect(latestQuery().get("sort")).toBe("updatedAt");
      expect(latestQuery().get("sortDir")).toBe(direction);
      await waitFor(() => expect(shownNames()).toEqual(["Updated order 2", "Updated order 1"]));
    },
  );

  it("shows a coalesced provider wait without pausing or disabling Run Now", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      lastDispatchStatus: "deferred",
      lastDispatchError: "auth_expired",
      providerReadinessWait: {
        waiting: true, count: 12, since: "2026-06-24T02:00:00Z",
        lastOccurrence: "2026-06-24T03:00:00Z", reason: "auth_expired",
      },
      permissions: { canEdit: true, canRunNow: true },
    });
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    await screen.findByRole("heading", { name: "Nightly detail sweep" });
    expect(screen.getAllByText("Waiting for provider").length).toBeGreaterThan(0);
    expect(screen.getByText("12 since 2026-06-24T02:00:00Z")).not.toBeNull();
    expect(screen.getByText("auth_expired")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("loads the recurring schedule detail route by the routed definition id", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      permissions: {
        canEdit: true,
        canRunNow: true,
        canDelete: true,
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    expect(document.querySelector('[data-entity-detail-frame="recurring"]')).not.toBeNull();
    expect(screen.getByRole("navigation", { name: "Schedule detail sections" })).not.toBeNull();
    expect(screen.getByRole("link", { name: "Overview" }).getAttribute("href")).toBe("#schedule-overview");
    expect(screen.getByRole("link", { name: "Runs" }).getAttribute("href")).toBe("#schedule-runs");
    expect(screen.getByRole("link", { name: "Configuration" }).getAttribute("href")).toBe("#schedule-configuration");
    expect(document.querySelector("#schedule-overview")?.getAttribute("aria-label")).toBe("Schedule detail summary");
    expect(document.querySelector("#schedule-configuration")?.getAttribute("aria-label")).toBe("Schedule configuration");
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByRole("button", { name: "Delete schedule" })).toBeNull();
    expect(screen.getAllByText("schedule-alpha").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("Daily at 02:00 (UTC)").length).toBeGreaterThanOrEqual(1);
    // Identifiers and the raw target payload sit behind closed disclosures.
    const details = screen.getByText("Temporal Schedule ID").closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(within(details).getByText("schedule-alpha")).not.toBeNull();
    expect(within(details).getByText("0 2 * * *")).not.toBeNull();
    expect(screen.queryByText("Definition ID: schedule-alpha")).toBeNull();
    fireEvent.click(within(details).getByText("Details"));
    expect(details.open).toBe(true);
    expect(screen.getByText("temporal-schedule-alpha")).not.toBeNull();
    const payload = screen.getByText(/"kind": "queue_task"/).closest("details") as HTMLDetailsElement;
    expect(payload.open).toBe(false);
    expect(within(payload).getByText("Target payload")).not.toBeNull();
    // Policy, last outcome and next run stay visible by default.
    expect(screen.getByText("Policy").closest("details")).toBeNull();
    expect(screen.getByText("Next Run").closest("details")).toBeNull();
    expect(screen.getByText("Last Dispatch Error").closest("details")).toBeNull();
    const h1s = screen.getAllByRole("heading", { level: 1 });
    expect(h1s).toHaveLength(1);
    expect(h1s[0]?.textContent).toBe("Nightly detail sweep");
    expect(document.title).toBe("Nightly detail sweep | MoonMind");
    expect(screen.getByText("MoonLadderStudios/MoonMind")).not.toBeNull();
    expect(screen.getByRole("columnheader", { name: "Actual Start" })).not.toBeNull();
    expect(screen.getByRole("columnheader", { name: "Dispatch" })).not.toBeNull();
    expect(screen.getByText("Started")).not.toBeNull();
    expect(screen.getByRole("link", { name: "workflow-from-schedule" }).getAttribute("href")).toBe(
      "/workflows/workflow-from-schedule?source=temporal",
    );
    expect(screen.queryByRole("heading", { name: "Steps" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Artifacts" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Logs" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Proposals" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Diagnostics" })).toBeNull();
    expect(fetchSpy.mock.calls.some(
      ([url]) => String(url) === "/console/schedules" || String(url).startsWith("/console/schedules?"),
    )).toBe(true);
    expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/console/schedules/schedule-alpha")).toBe(true);
    expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/console/schedules/schedule-alpha/runs?limit=200")).toBe(true);
    expect(screen.getByRole("complementary", { name: "Recurring schedule navigation" })).not.toBeNull();
    const sidebarTable = screen.getByRole("table", { name: "Recurring schedule list table slice" });
    expect(sidebarTable).not.toBeNull();
    expect(within(sidebarTable).getByRole("columnheader").textContent).toContain("Recurring");
    expect(screen.queryByRole("searchbox", { name: "Recurring schedule sidebar filter" })).toBeNull();
    expect(screen.getByRole("link", { name: /Nightly detail sweep/ }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByRole("button", { name: "Edit schedule" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "Run now" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "Pause schedule" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /delete schedule/i })).toBeNull();
  });

  it("allows global operator schedule details to expose edit and run actions", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      scopeType: "global",
      scopeRef: "global",
      permissions: {
        canEdit: true,
        canRunNow: true,
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    expect(screen.getByText("global / global")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("maps forbidden detail responses to the normal unauthorized state without schedule disclosure", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: true, json: async () => detailRuns } as Response;
      }
      if (url === "/console/schedules" || url.startsWith("/console/schedules?")) {
        return { ok: true, json: async () => ({ items: [] }) } as Response;
      }
      if (url === "/console/schedules/schedule-alpha") {
        return { ok: false, status: 403, statusText: "Forbidden", json: async () => ({}) } as Response;
      }
      throw new Error(`Unexpected fetch GET ${url}`);
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByText("You do not have access to this recurring schedule.")).not.toBeNull();
    expect(screen.getByRole("link", { name: "Back to recurring schedules" }).getAttribute("href")).toBe("/schedules");
    expect(screen.queryByRole("heading", { name: "Nightly detail sweep" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit schedule" })).toBeNull();
  });

  it("maps missing detail responses to the normal not-found state without schedule disclosure", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: true, json: async () => detailRuns } as Response;
      }
      if (url === "/console/schedules/schedule-alpha") {
        return { ok: false, status: 404, statusText: "Not Found", json: async () => ({}) } as Response;
      }
      throw new Error(`Unexpected fetch GET ${url}`);
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByText("Recurring schedule not found.")).not.toBeNull();
    expect(screen.queryByRole("heading", { name: "Nightly detail sweep" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Run now" })).toBeNull();
  });

  it("keeps read-only schedule details visible while disabling edit and run actions with an explanation", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      permissions: {
        canEdit: false,
        canRunNow: false,
        disabledReasons: {
          canEdit: "Operator access is required to edit this schedule.",
          canRunNow: "Operator access is required to run this schedule.",
        },
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    expect(screen.getByText("Operator access is required to edit this schedule. Operator access is required to run this schedule.")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Pause schedule" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "Delete schedule" })).toBeNull();
  });

  it("allows personal schedule owners to delete when the delete contract is available", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      permissions: {
        canEdit: true,
        canRunNow: true,
        canDelete: true,
      },
    });
    renderWithClient(<SchedulesPage payload={detailPayloadWithDelete} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    const deleteButton = screen.getByRole("button", { name: "Delete schedule" }) as HTMLButtonElement;
    expect(deleteButton.disabled).toBe(false);
    fireEvent.click(deleteButton);
    const dialog = screen.getByRole("dialog", { name: "Delete schedule" });
    expect(dialog).not.toBeNull();
    const confirmButton = within(dialog).getByRole("button", { name: "Delete schedule" }) as HTMLButtonElement;
    expect(confirmButton.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Type DELETE to confirm"), {
      target: { value: "DELETE" },
    });
    expect(confirmButton.disabled).toBe(false);
    fireEvent.click(confirmButton);

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, init]) => (
          String(url) === "/console/schedules/schedule-alpha"
          && String(init?.method || "GET").toUpperCase() === "DELETE"
        )),
      ).toBe(true);
    });
    await waitFor(() => {
      expect(navigateTo).toHaveBeenCalledWith("/schedules");
    });
  });

  it("explains missing delete permission when the delete contract is available", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      permissions: {
        canEdit: true,
        canRunNow: true,
        canDelete: false,
        disabledReasons: {
          canDelete: "Only the schedule owner can delete this schedule.",
        },
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayloadWithDelete} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Delete schedule" })).toBeNull();
    expect(screen.getByText("Only the schedule owner can delete this schedule.")).not.toBeNull();
  });

  it("does not let disabled schedule state override read-only action visibility", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      enabled: false,
      permissions: {
        canEdit: false,
        canRunNow: false,
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByText("Paused")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("does not let attention state override authorized edit and run actions", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      lastDispatchStatus: "dispatch_error",
      lastDispatchError: "Adapter rejected schedule",
      permissions: {
        canEdit: true,
        canRunNow: true,
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByText("Needs attention")).not.toBeNull();
    expect(screen.getByText("Adapter rejected schedule")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("keeps read-only action gates when run history has a partial error", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: false, statusText: "Runs unavailable", json: async () => ({}) } as Response;
      }
      if (url === "/console/schedules/schedule-alpha") {
        return {
          ok: true,
          json: async () => ({
            ...detailSchedule,
            permissions: {
              canEdit: false,
              canRunNow: false,
            },
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch GET ${url}`);
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    expect(await screen.findByText("Failed to fetch schedule runs: Runs unavailable")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Edit schedule" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("ignores malformed schedule route ids instead of throwing during render", async () => {
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items: [] }),
    } as Response);

    renderWithClient(
      <SchedulesPage
        payload={{
          ...detailPayload,
          initialData: {
            dashboardConfig: {
              initialPath: "/schedules/%",
              sources: {
                schedules: {
                  list: "/console/schedules?scope=personal",
                },
              },
            },
          },
        }}
      />,
    );

    expect(await screen.findByText("No recurring schedules yet. Create one from the workflow page.")).not.toBeNull();
    expect(fetchSpy.mock.calls[0]?.[0]).toBe("/console/schedules?limit=50&sort=updatedAt&sortDir=desc");
  });

  it("reviews renewed authority before replacing the scheduled target and rejects stale edited proposals", async () => {
    const review = { schemaVersion: 'assessment-engagement/v1', authorizationRef: 'payments', authorizationGeneration: 'new-generation', scopeDigest: 'scope', proposalDigest: 'proposal', scope: {}, sections: [{ label: 'Continuing limits', items: ['Four occurrences only'] }], limitations: [] };
    mockScheduleDetailFetch(fetchSpy, { target: { workflowType: 'MoonMind.UserWorkflow', initialParameters: { workflow: { instructions: 'Inspect' }, assessmentAuthorizationRef: 'payments', assessmentReview: { ...review, authorizationGeneration: 'old-generation' } } } });
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((url, init) => String(url) === '/api/executions/assessment-proposal' ? Promise.resolve(new Response(JSON.stringify(review))) : original(url, init));
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    await screen.findByRole('heading', { name: 'Nightly detail sweep' });
    expect(screen.getByRole('heading', { name: 'Recorded rules of engagement' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Edit schedule' }));
    fireEvent.click(screen.getByRole('button', { name: 'Review current assessment authority' }));
    await screen.findByRole('button', { name: 'Use reviewed authority' });
    const input = screen.getByLabelText('Target Workflow Parameters');
    const changed = JSON.parse((input as HTMLTextAreaElement).value);
    changed.initialParameters.workflow.instructions = 'Changed instructions';
    fireEvent.change(input, { target: { value: JSON.stringify(changed) } });
    expect(screen.queryByRole('button', { name: 'Use reviewed authority' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Review current assessment authority' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Use reviewed authority' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save schedule' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(true));
    const patch = JSON.parse(String(fetchSpy.mock.calls.find(([, init]) => init?.method === 'PATCH')![1]!.body));
    expect(patch.target.initialParameters.assessmentReview).toEqual(review);
    expect(patch.target.initialParameters.workflow.instructions).toBe('Changed instructions');
  });

  it.each(["custom", "preset"] as const)("reopens the saved %s Action and keeps it on a schedule-only edit", async (action) => {
    const target = {
      workflowType: "MoonMind.UserWorkflow",
      initialParameters: { ...handoffs.context, task: handoffs.tasks[action] },
    };
    mockScheduleDetailFetch(fetchSpy, { target });
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit schedule" }));
    const params = screen.getByLabelText("Target Workflow Parameters") as HTMLTextAreaElement;
    expect(JSON.parse(params.value)).toEqual(target);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Nightly docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    const edits = () => fetchSpy.mock.calls.filter(([, init]) => init?.method === "PATCH");
    await waitFor(() => expect(edits()).toHaveLength(1));
    expect(JSON.parse(String(edits()[0]?.[1]?.body))).toEqual({ name: "Nightly docs", version: 1 });
    expect(fetchSpy.mock.calls.some(([url]) => String(url).includes("/presets"))).toBe(false);
  });

  it("keeps update requests keyed by the route definition id", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Nightly detail sweep updated" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    await waitFor(() => {
      const updateCall = fetchSpy.mock.calls.find(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      ));
      expect(updateCall).toBeDefined();
      expect(JSON.parse(String(updateCall?.[1]?.body || "{}"))).toEqual({
        name: "Nightly detail sweep updated",
        version: 1,
      });
    });
    expect(screen.getAllByText("schedule-alpha").length).toBeGreaterThanOrEqual(1);
  });

  it("sends an empty description when the edit form clears an existing description", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Description"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    await waitFor(() => {
      const updateCall = fetchSpy.mock.calls.find(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      ));
      expect(updateCall).toBeDefined();
      expect(JSON.parse(String(updateCall?.[1]?.body || "{}"))).toEqual({
        description: "",
        version: 1,
      });
    });
  });

  it("edits policy and target workflow parameters through the backend update contract", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      target: {
        workflowType: "MoonMind.WorkflowExecution",
        initialParameters: {
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
        },
      },
      policy: {
        overlap: { mode: "skip", maxConcurrentRuns: 1 },
        catchup: { mode: "last", maxBackfill: 3 },
        jitterSeconds: 0,
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Overlap Policy"), { target: { value: "buffer_one" } });
    fireEvent.change(screen.getByLabelText("Catchup Policy"), { target: { value: "all" } });
    fireEvent.change(screen.getByLabelText("Jitter Seconds"), { target: { value: "45" } });
    fireEvent.change(screen.getByLabelText("Target Workflow Parameters"), {
      target: {
        value: JSON.stringify({
          workflowType: "MoonMind.WorkflowExecution",
          initialParameters: {
            repository: "MoonLadderStudios/MoonMind",
            branch: "release",
          },
        }, null, 2),
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    await waitFor(() => {
      const updateCall = fetchSpy.mock.calls.find(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      ));
      expect(updateCall).toBeDefined();
      expect(JSON.parse(String(updateCall?.[1]?.body || "{}"))).toEqual({
        policy: {
          overlap: { mode: "buffer_one", maxConcurrentRuns: 1 },
          catchup: { mode: "all", maxBackfill: 3 },
          jitterSeconds: 45,
        },
        target: {
          workflowType: "MoonMind.WorkflowExecution",
          initialParameters: {
            repository: "MoonLadderStudios/MoonMind",
            branch: "release",
          },
        },
        version: 1,
      });
    });
  });

  it("previews the edited cron as a readable cadence while keeping the raw expression editable", async () => {
    mockScheduleDetailFetch(fetchSpy, { permissions: { canEdit: true, canRunNow: true } });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    const cron = screen.getByLabelText("Cron") as HTMLInputElement;
    expect(cron.value).toBe("0 2 * * *");
    const preview = document.getElementById(cron.getAttribute("aria-describedby") || "");
    expect(preview?.textContent).toBe("Runs daily at 02:00 (UTC)");
    fireEvent.change(cron, { target: { value: "0 9 * * 1-5" } });
    expect(preview?.textContent).toBe("Runs weekdays at 09:00 (UTC)");
    fireEvent.change(cron, { target: { value: "0 9 1 6 *" } });
    expect(preview?.textContent).toBe("Custom cron expression (UTC)");
  });

  it("keeps a non-default overlap and catch-up policy visible on the detail page", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      policy: { overlap: { mode: "allow" }, catchup: { mode: "all" } },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    const policy = screen.getByText("Allow / All");
    expect(policy.closest("details")).toBeNull();
  });

  it("shows submitted cron and timezone feedback and blocks invalid saves", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Cron"), { target: { value: "bad cron" } });
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "Mars/Base" } });

    expect(screen.queryByText("Cron must contain exactly 5 fields.")).toBeNull();
    expect(screen.queryByText("Timezone 'Mars/Base' is invalid.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    expect(await screen.findByText("Cron must contain exactly 5 fields.")).not.toBeNull();
    expect(screen.getByText("Timezone 'Mars/Base' is invalid.")).not.toBeNull();
    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, init]) => (
          String(url) === "/console/schedules/schedule-alpha"
          && String(init?.method || "GET").toUpperCase() === "PATCH"
        )),
      ).toBe(false);
    });
  });

  it("does not patch when saving an unchanged schedule", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Save schedule" })).toBeNull();
    });
    expect(
      fetchSpy.mock.calls.some(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      )),
    ).toBe(false);
  });

  it("does not patch target values when only JSON object key order changes", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      target: {
        workflowType: "MoonMind.WorkflowExecution",
        initialParameters: {
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
        },
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Target Workflow Parameters"), {
      target: {
        value: JSON.stringify({
          initialParameters: {
            branch: "main",
            repository: "MoonLadderStudios/MoonMind",
          },
          workflowType: "MoonMind.WorkflowExecution",
        }, null, 2),
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Save schedule" })).toBeNull();
    });
    expect(
      fetchSpy.mock.calls.some(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      )),
    ).toBe(false);
  });

  it("blocks editing unsupported catchup modes instead of rewriting them", async () => {
    mockScheduleDetailFetch(fetchSpy, {
      policy: {
        overlap: { mode: "skip" },
        catchup: { mode: "latest" },
      },
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Jitter Seconds"), { target: { value: "30" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));

    expect(await screen.findByText("Catchup policy 'latest' is not supported for editing.")).not.toBeNull();
    expect(
      fetchSpy.mock.calls.some(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
      )),
    ).toBe(false);
  });

  it("reports update and run failures separately", async () => {
    fetchSpy.mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      if (url === "/console/schedules/schedule-alpha" && method === "PATCH") {
        return { ok: false, statusText: "Update rejected", json: async () => ({}) } as Response;
      }
      if (url === "/console/schedules/schedule-alpha/run" && method === "POST") {
        return { ok: false, statusText: "Run rejected", json: async () => ({}) } as Response;
      }
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: true, json: async () => detailRuns } as Response;
      }
      if (url === "/console/schedules/schedule-alpha") {
        return { ok: true, json: async () => detailSchedule } as Response;
      }
      throw new Error(`Unexpected fetch ${method} ${url}`);
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Nightly detail sweep updated" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));

    expect(await screen.findByText("Failed to update schedule: Update rejected")).not.toBeNull();
    expect(await screen.findByText("Failed to run schedule: Run rejected")).not.toBeNull();
  });

  it("renders non-Error schedule detail failures without unsafe casts", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: true, json: async () => detailRuns } as Response;
      }
      throw "schedule unavailable";
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect((await screen.findByRole("alert")).textContent).toContain("schedule unavailable");
  });

  it("runs schedules from the same routed definition id and leaves run links on workflow detail routes", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, init]) => (
          String(url) === "/console/schedules/schedule-alpha/run"
          && String(init?.method || "GET").toUpperCase() === "POST"
        )),
      ).toBe(true);
    });
    expect(screen.getByRole("link", { name: "workflow-from-schedule" }).getAttribute("href")).toBe(
      "/workflows/workflow-from-schedule?source=temporal",
    );
    expect(screen.getAllByText("schedule-alpha").length).toBeGreaterThanOrEqual(1);
  });

  it("shows each run's dispatch result separately from its execution outcome", async () => {
    mockScheduleDetailFetch(fetchSpy);
    const fallback = fetchSpy.getMockImplementation()!;
    const run = detailRuns.items[0]!;
    fetchSpy.mockImplementation(async (input, init) => (
      String(input) === "/console/schedules/schedule-alpha/runs?limit=200"
        ? ({ ok: true, json: async () => ({ items: [
          { ...run, execution: { state: "completed", objectiveOutcome: "succeeded",
            completionDisposition: "gated_continuation" } },
          { ...run, id: "run-failed", temporalWorkflowId: "workflow-failed",
            execution: { state: "failed" } },
          { ...run, id: "run-unobserved", temporalWorkflowId: "workflow-unobserved", startedAt: null },
          { ...run, id: "run-skipped", outcome: "skipped", temporalWorkflowId: null, startedAt: null },
        ] }) } as Response)
        : fallback(input, init)
    ));

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    const table = await screen.findByRole("table", { name: "Schedule runs" });
    await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(5));
    const headers = within(table).getAllByRole("columnheader").map((cell) => cell.textContent);
    const dispatchColumn = headers.indexOf("Dispatch");
    const executionColumn = headers.indexOf("Execution");
    expect(dispatchColumn).toBeGreaterThanOrEqual(0);
    expect(executionColumn).toBeGreaterThanOrEqual(0);
    const cellsOf = (row: HTMLElement) => within(row).getAllByRole("cell").map((cell) => cell.textContent);
    const [, handedOff, failed, unobserved, skipped] = within(table).getAllByRole("row") as HTMLElement[];
    expect(cellsOf(handedOff!)[dispatchColumn]).toBe("Enqueued");
    expect(cellsOf(handedOff!)[executionColumn]).toBe("Handed off");
    expect(cellsOf(failed!)[dispatchColumn]).toBe("Enqueued");
    expect(cellsOf(failed!)[executionColumn]).toBe("Failed");
    expect(cellsOf(unobserved!)[dispatchColumn]).toBe("Enqueued");
    expect(cellsOf(unobserved!)[executionColumn]).toBe("-");
    expect(cellsOf(skipped!)[dispatchColumn]).toBe("Skipped");
    expect(cellsOf(skipped!)[executionColumn]).toBe("-");
  });

  it.each([
    ['enqueued', 'Execution started', 'workflow-new'],
    ['skipped', 'Already running; no new execution started', 'workflow-active'],
    ['pending_dispatch', 'Waiting for execution evidence', null],
    ['dispatch_error', 'Request unconfirmed; check schedule history before retrying', null],
  ])('shows truthful %s Run now evidence and links', async (outcome, label, workflowId) => {
    mockScheduleDetailFetch(fetchSpy);
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(async (input, init) => {
      if (String(input).endsWith('/run') && init?.method === 'POST') {
        expect((init.headers as Record<string, string>)['Idempotency-Key']).toBeTruthy();
        return { ok: true, json: async () => ({ ...detailRuns.items[0], id: 'observed-manual',
          outcome, message: null, temporalWorkflowId: workflowId, trigger: 'manual' }) } as Response;
      }
      return fallback(input, init);
    });
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    await screen.findByRole('heading', { name: 'Nightly detail sweep' });
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }));
    const link = await screen.findByRole('link', { name: label! });
    expect(link.getAttribute('href')).toBe(workflowId
      ? `/workflows/${workflowId}?source=temporal` : '/schedules/schedule-alpha');
  });

  it('reuses the same request identity after an uncertain HTTP response', async () => {
    mockScheduleDetailFetch(fetchSpy);
    const fallback = fetchSpy.getMockImplementation()!;
    const keys: string[] = [];
    fetchSpy.mockImplementation(async (input, init) => {
      if (String(input).endsWith('/run') && init?.method === 'POST') {
        const key = (init.headers as Record<string, string>)['Idempotency-Key'];
        expect(key).toBeTruthy();
        keys.push(key!);
        if (keys.length === 1) throw new Error('response lost');
      }
      return fallback(input, init);
    });
    renderWithClient(<SchedulesPage payload={detailPayload} />);
    await screen.findByRole('heading', { name: 'Nightly detail sweep' });
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }));
    await screen.findByText('response lost');
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }));
    await waitFor(() => expect(keys).toHaveLength(2));
    expect(keys[0]).toBe(keys[1]);
  });

  it("disables pause and resume while editing schedule configuration", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    const pauseButton = screen.getByRole("button", { name: "Pause schedule" }) as HTMLButtonElement;
    expect(pauseButton.disabled).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));

    expect((screen.getByRole("button", { name: "Pause schedule" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("preserves unsaved edits when a pending pause update resolves after editing starts", async () => {
    let resolvePause: ((response: Response) => void) | undefined;
    fetchSpy.mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      if (url === "/console/schedules/schedule-alpha" && method === "PATCH") {
        return new Promise<Response>((resolve) => {
          resolvePause = resolve;
        });
      }
      if (url === "/console/schedules/schedule-alpha/run" && method === "POST") {
        return { ok: true, json: async () => ({ ...detailRuns.items[0], id: "run-manual", trigger: "manual" }) } as Response;
      }
      if (url === "/console/schedules/schedule-alpha/runs?limit=200") {
        return { ok: true, json: async () => detailRuns } as Response;
      }
      if (url === "/console/schedules/schedule-alpha") {
        return { ok: true, json: async () => detailSchedule } as Response;
      }
      throw new Error(`Unexpected fetch ${method} ${url}`);
    });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Pause schedule" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit schedule" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Unsaved schedule name" } });

    await waitFor(() => {
      expect(resolvePause).toBeDefined();
    });
    resolvePause?.({
      ok: true,
      json: async () => ({ ...detailSchedule, enabled: false }),
    } as Response);

    await waitFor(() => {
      expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Unsaved schedule name");
      expect((screen.getByLabelText("Enabled") as HTMLInputElement).checked).toBe(false);
    });
  });

  it("pauses schedules through the detail update contract", async () => {
    mockScheduleDetailFetch(fetchSpy);

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Pause schedule" }));

    await waitFor(() => {
      const pauseCall = fetchSpy.mock.calls.find(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
        && JSON.parse(String(init?.body || "{}")).enabled === false
      ));
      expect(pauseCall).toBeDefined();
      expect(JSON.parse(String(pauseCall?.[1]?.body || "{}"))).toEqual({
        enabled: false,
        version: 1,
      });
    });
  });

  it("resumes paused schedules through the detail update contract", async () => {
    mockScheduleDetailFetch(fetchSpy, { enabled: false });

    renderWithClient(<SchedulesPage payload={detailPayload} />);

    expect(await screen.findByRole("heading", { name: "Nightly detail sweep" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Resume schedule" }));

    await waitFor(() => {
      const resumeCall = fetchSpy.mock.calls.find(([url, init]) => (
        String(url) === "/console/schedules/schedule-alpha"
        && String(init?.method || "GET").toUpperCase() === "PATCH"
        && JSON.parse(String(init?.body || "{}")).enabled === true
      ));
      expect(resumeCall).toBeDefined();
      expect(JSON.parse(String(resumeCall?.[1]?.body || "{}"))).toEqual({
        enabled: true,
        version: 1,
      });
    });
  });
});
