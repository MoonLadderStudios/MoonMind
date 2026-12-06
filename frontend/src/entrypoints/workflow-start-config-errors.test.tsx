import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { createDashboardQueryClient } from "../boot/queryClient";
import type { BootPayload } from "../boot/parseBootPayload";
import { DashboardToastProvider } from "../components/dashboard/DashboardToast";
import { WorkflowStartPage } from "./workflow-start";

// MoonLadderStudios/MoonMind#5506: a permanent 4xx on a Create configuration
// query must show its error at once under the production retry policy, not
// after three backoff retries (about seven seconds).

const payload: BootPayload = {
  page: "workflow-start",
  apiBase: "/api",
  initialData: {
    dashboardConfig: {
      sources: {
        temporal: { create: "/api/executions", artifactCreate: "/api/artifacts" },
        github: { branches: "/api/github/branches?repository={repository}" },
      },
      system: {
        defaultRepository: "MoonLadderStudios/MoonMind",
        defaultAgentRuntime: "codex_cli",
        defaultTaskModel: "gpt-5.4",
        defaultTaskEffort: "medium",
        defaultPublishMode: "pr",
        defaultTaskModelByRuntime: { codex_cli: "gpt-5.4" },
        defaultTaskEffortByRuntime: { codex_cli: "medium" },
        supportedAgentRuntimes: ["codex_cli"],
        providerProfiles: { list: "/api/v1/provider-profiles" },
      },
    },
  },
};

function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Create configuration query failures", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState({}, "Create Workflow", "/workflows/new");
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it.each([401, 403, 404])(
    "shows a %s provider-profile failure without retrying it",
    async (status) => {
      fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input) => {
        const url = String(input);
        if (url.startsWith("/api/v1/provider-profiles")) {
          return json({ detail: "Not allowed" }, status);
        }
        if (url.startsWith("/api/workflows/skills")) {
          return json({ items: { worker: [] }, legacyItems: [] });
        }
        return json({});
      });

      render(
        <QueryClientProvider client={createDashboardQueryClient()}>
          <DashboardToastProvider>
            <MemoryRouter initialEntries={["/workflows/new"]}>
              <WorkflowStartPage payload={payload} />
            </MemoryRouter>
          </DashboardToastProvider>
        </QueryClientProvider>,
      );

      // The default findBy timeout (1s) is shorter than the first retry delay.
      expect(await screen.findByText("Failed to load provider profiles.")).toBeTruthy();
      const profileRequests = fetchSpy.mock.calls.filter(([input]) =>
        String(input).startsWith("/api/v1/provider-profiles"),
      );
      expect(profileRequests).toHaveLength(1);
    },
  );
});
