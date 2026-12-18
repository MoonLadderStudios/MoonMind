import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import type { BootPayload } from "../boot/parseBootPayload";
import { navigateTo } from "../lib/navigation";
import { renderWithClient } from "../utils/test-utils";
import { WorkflowStartPage } from "./workflow-start";

vi.mock("../lib/navigation", () => ({ navigateTo: vi.fn() }));

const LA = "America/Los_Angeles";

const payload: BootPayload = {
  page: "workflow-start",
  apiBase: "/api",
  initialData: {
    dashboardConfig: {
      sources: {
        temporal: { create: "/api/executions", list: "/api/executions", artifactCreate: "/api/artifacts" },
        github: { branches: "/api/github/branches?repository={repository}" },
      },
      system: {
        defaultRepository: "MoonLadderStudios/MoonMind",
        defaultAgentRuntime: "claude_code",
        defaultPublishMode: "pr",
        supportedAgentRuntimes: ["claude_code"],
        providerProfiles: { list: "/api/v1/provider-profiles" },
      },
      features: { temporalDashboard: { temporalTaskEditing: true } },
    },
  },
};

type Json = Record<string, unknown>;

describe("Create form natural-language schedule conversion", () => {
  let fetchSpy: MockInstance;
  let convertResponse: Json;

  const posts = (url: string) =>
    fetchSpy.mock.calls.filter(([input, init]) => String(input) === url && init?.method === "POST");

  beforeEach(() => {
    window.history.pushState({}, "Workflow Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    convertResponse = { status: "ok", cron: "0 9 * * 1-5", timezone: LA };
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response;
      if (url === "/api/executions/schedule-conversions") return ok(convertResponse);
      if (url.startsWith("/api/v1/provider-profiles")) {
        return ok([{ profile_id: "claude-main", runtime_id: "claude_code", account_label: "Claude", is_default: true }]);
      }
      if (url.startsWith("/api/workflows/skills")) return ok({ items: { worker: [] } });
      if (url.startsWith("/api/github/branches")) {
        return ok({ items: [{ value: "main", label: "main", source: "github" }], defaultBranch: "main", error: null });
      }
      return ok({});
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    vi.restoreAllMocks();
  });

  async function openRecurring() {
    renderWithClient(<WorkflowStartPage payload={payload} />);
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Sweep the repository." } });
    fireEvent.change(screen.getByLabelText("Schedule Mode"), { target: { value: "recurring" } });
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: LA } });
    // The form's default Provider Profile is the one conversion uses.
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("claude-main"));
    return screen.getByLabelText("Describe the schedule") as HTMLInputElement;
  }

  it("fills the recurring cron and shows its cadence without creating anything", async () => {
    const description = await openRecurring();

    fireEvent.change(description, { target: { value: "Every weekday at 9am" } });
    expect(posts("/api/executions/schedule-conversions")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    await waitFor(() => expect((screen.getByLabelText("Cron Expression") as HTMLInputElement).value).toBe("0 9 * * 1-5"));
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe(LA);
    expect(screen.getByText(`Weekdays at 09:00 (${LA})`)).not.toBeNull();
    const body = JSON.parse(String(posts("/api/executions/schedule-conversions")[0]![1]!.body));
    expect(body).toMatchObject({ text: "Every weekday at 9am", timezone: LA, profileId: "claude-main" });
    // Conversion never creates the schedule or a workflow.
    expect(posts("/api/executions")).toHaveLength(0);
    expect(navigateTo).not.toHaveBeenCalled();
  });

  it("converts on Enter without submitting the Create form", async () => {
    const description = await openRecurring();

    fireEvent.change(description, { target: { value: "Every weekday at 9am" } });
    fireEvent.keyDown(description, { key: "Enter" });

    await waitFor(() => expect(posts("/api/executions/schedule-conversions")).toHaveLength(1));
    expect(posts("/api/executions")).toHaveLength(0);
  });

  it("keeps a manually entered cron when conversion is unavailable", async () => {
    convertResponse = { status: "unavailable", message: "Provider Profile claude-main has no Haiku or Luna tier." };
    const description = await openRecurring();
    fireEvent.change(screen.getByLabelText("Cron Expression"), { target: { value: "0 8 * * *" } });

    fireEvent.change(description, { target: { value: "Every weekday at 9am" } });
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    expect(await screen.findByText(/has no Haiku or Luna tier\./)).not.toBeNull();
    expect((screen.getByLabelText("Cron Expression") as HTMLInputElement).value).toBe("0 8 * * *");
  });
});
