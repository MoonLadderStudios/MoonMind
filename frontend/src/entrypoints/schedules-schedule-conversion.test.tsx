import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import type { BootPayload } from "../boot/parseBootPayload";
import { renderWithClient } from "../utils/test-utils";
import { SchedulesPage } from "./schedules";

vi.mock("../lib/navigation", () => ({ navigateTo: vi.fn() }));

const LA = "America/Los_Angeles";

const schedule = {
  id: "schedule-alpha",
  name: "Nightly sweep",
  description: "",
  enabled: true,
  scheduleType: "cron",
  cron: "0 2 * * *",
  timezone: LA,
  scopeType: "personal",
  scopeRef: "user-1",
  target: {
    workflowType: "MoonMind.UserWorkflow",
    initialParameters: {
      task: {
        instructions: "Sweep the repository.",
        runtime: { mode: "claude_code", providerProfileRef: "claude-main" },
      },
    },
  },
  policy: { overlap: { mode: "skip" }, catchup: { mode: "last" } },
  version: 1,
  createdAt: "2026-06-20T00:00:00Z",
  updatedAt: "2026-06-24T00:00:00Z",
};

const payload: BootPayload = {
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

type Json = Record<string, unknown>;

describe("Schedule editor natural-language conversion", () => {
  let fetchSpy: MockInstance;
  let convertResponse: Json;
  let resultResponses: Array<Json | Promise<Json>>;

  const calls = (match: (url: string, method: string) => boolean) =>
    fetchSpy.mock.calls.filter(([input, init]) =>
      match(String(input), String(init?.method || "GET").toUpperCase()),
    );
  const conversions = () => calls((url, method) => url === "/api/executions/schedule-conversions" && method === "POST");
  const saves = () => calls((url, method) => url.startsWith("/console/schedules/schedule-alpha") && method === "PATCH");

  beforeEach(() => {
    window.history.pushState({}, "Schedule", "/schedules/schedule-alpha");
    convertResponse = {
      status: "pending",
      execution: { workflowId: "mm:convert-1", detailHref: "/workflows/mm:convert-1" },
      deadlineSeconds: 900,
    };
    resultResponses = [];
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || "GET").toUpperCase();
      const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response;
      if (url === "/api/executions/schedule-conversions" && method === "POST") return ok(convertResponse);
      if (url === "/api/executions/mm%3Aconvert-1/schedule-conversion") {
        return ok(await (resultResponses.shift() ?? { status: "pending" }));
      }
      if (url === "/console/schedules/schedule-alpha" && method === "PATCH") {
        return ok({ ...schedule, ...(JSON.parse(String(init?.body || "{}")) as object) });
      }
      if (url === "/console/schedules/schedule-alpha") return ok(schedule);
      if (url.startsWith("/console/schedules/schedule-alpha/runs")) return ok({ items: [] });
      if (url.startsWith("/console/schedules")) return ok({ items: [schedule] });
      if (url.startsWith("/api/v1/provider-profiles")) {
        return ok([{ profile_id: "claude-main", runtime_id: "claude_code", account_label: "Claude", is_default: true, enabled: true }]);
      }
      return ok({});
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    vi.restoreAllMocks();
  });

  async function openEditor() {
    renderWithClient(<SchedulesPage payload={payload} />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit schedule" }));
    return screen.getByLabelText("Describe the schedule") as HTMLInputElement;
  }

  it("fills only the draft cron and timezone after an explicit Convert", async () => {
    resultResponses = [{ status: "ok", cron: "0 9 * * 1-5", timezone: LA }];
    const description = await openEditor();

    fireEvent.change(description, { target: { value: "Every weekday at 9am" } });
    // Typing never runs inference.
    expect(conversions()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    await waitFor(() => expect((screen.getByLabelText("Cron") as HTMLInputElement).value).toBe("0 9 * * 1-5"));
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe(LA);
    expect(screen.getByText(/Runs weekdays at 09:00/i)).not.toBeNull();
    expect(screen.getByRole("link", { name: "Open the conversion run" }).getAttribute("href")).toBe("/workflows/mm:convert-1");
    const [, init] = conversions()[0]!;
    const body = JSON.parse(String(init?.body));
    expect(body).toMatchObject({ text: "Every weekday at 9am", timezone: LA, profileId: "claude-main" });
    expect(body.requestId).toEqual(expect.any(String));
    // Conversion never saves the schedule; Save does, with the converted draft.
    expect(saves()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    await waitFor(() => expect(saves()).toHaveLength(1));
    expect(JSON.parse(String(saves()[0]![1]!.body))).toMatchObject({ cron: "0 9 * * 1-5" });
    expect(conversions()).toHaveLength(1);
  });

  it("keeps the draft and shows the reason when cron cannot express the schedule", async () => {
    resultResponses = [{ status: "unsupported", reason: "Cron cannot express the last business day." }];
    const description = await openEditor();

    fireEvent.change(description, { target: { value: "Last business day of the month" } });
    fireEvent.keyDown(description, { key: "Enter" });

    expect(await screen.findByText(/Cron cannot express the last business day\./)).not.toBeNull();
    expect((screen.getByLabelText("Cron") as HTMLInputElement).value).toBe("0 2 * * *");
    expect(saves()).toHaveLength(0);
  });

  it("ignores a result that arrives after the timezone changed", async () => {
    let finish!: (value: Json) => void;
    resultResponses = [new Promise<Json>((resolve) => { finish = resolve; })];
    const description = await openEditor();

    fireEvent.change(description, { target: { value: "Every day at 9am" } });
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));
    await waitFor(() => expect(finish).toBeDefined());
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "Europe/Paris" } });
    finish({ status: "ok", cron: "0 9 * * *", timezone: LA });

    await waitFor(() => expect(screen.queryByText("Converting…")).toBeNull());
    expect((screen.getByLabelText("Cron") as HTMLInputElement).value).toBe("0 2 * * *");
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe("Europe/Paris");
  });
});
