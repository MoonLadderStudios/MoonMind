import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { ScheduleConversionField } from "./ScheduleConversionField";

type Json = Record<string, unknown>;

describe("ScheduleConversionField", () => {
  let fetchSpy: MockInstance;
  let start: () => Promise<Response>;
  let result: () => Json;
  let cancel: () => Promise<Response>;

  const calls = (suffix: string) =>
    fetchSpy.mock.calls.filter(([input]) => String(input).endsWith(suffix));

  beforeEach(() => {
    start = async () => ({
      ok: true,
      json: async () => ({ status: "pending", execution: { workflowId: "mm:c1" }, deadlineSeconds: 900 }),
    }) as Response;
    result = () => ({ status: "pending" });
    cancel = async () => ({ ok: true, json: async () => ({ workflowId: "mm:c1", status: "canceled" }) }) as Response;
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/schedule-conversions")) return start();
      if (url.endsWith("/schedule-conversion")) return { ok: true, json: async () => result() } as Response;
      if (url.endsWith("/cancel")) return cancel();
      return { ok: true, json: async () => ({}) } as Response;
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function renderField(onConverted = vi.fn()) {
    render(
      <ScheduleConversionField
        executionsEndpoint="/api/executions/"
        timezone="UTC"
        profileId="claude-main"
        onConverted={onConverted}
        pollIntervalMs={1}
        cancelTimeoutMs={50}
      />,
    );
    fireEvent.change(screen.getByLabelText("Describe the schedule"), { target: { value: "Every day at 9am" } });
    return onConverted;
  }

  it("cancels the helper run at the deadline and leaves the draft alone", async () => {
    start = async () => ({
      ok: true,
      json: async () => ({ status: "pending", execution: { workflowId: "mm:c1" }, deadlineSeconds: 0.02 }),
    }) as Response;
    const onConverted = renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    expect(await screen.findByText(/took too long and was canceled/)).not.toBeNull();
    expect(calls("/api/executions/mm%3Ac1/cancel")).toHaveLength(1);
    expect(onConverted).not.toHaveBeenCalled();
  });

  const quickDeadline = () => {
    start = async () => ({
      ok: true,
      json: async () => ({ status: "pending", execution: { workflowId: "mm:c1" }, deadlineSeconds: 0.05 }),
    }) as Response;
  };
  const never = <T,>() => new Promise<T>(() => undefined);

  it.each([
    ["the response", () => never<Response>()],
    ["the body", async () => ({ ok: true, json: () => never<Json>() }) as unknown as Response],
  ])("cancels at the deadline when %s of a result read stalls", async (_name, stalled) => {
    quickDeadline();
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/schedule-conversions")) return start();
      if (url.endsWith("/schedule-conversion")) return stalled();
      return cancel();
    });
    const onConverted = renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    expect(await screen.findByText(/took too long and was canceled/)).not.toBeNull();
    expect(calls("/api/executions/mm%3Ac1/cancel")).toHaveLength(1);
    const [, init] = calls("/schedule-conversion")[0]!;
    expect((init?.signal as AbortSignal).aborted).toBe(true);
    expect(onConverted).not.toHaveBeenCalled();
  });

  it("reports a refused cancellation instead of claiming the run stopped", async () => {
    quickDeadline();
    cancel = async () => ({
      ok: false,
      status: 409,
      text: async () => JSON.stringify({ detail: { code: "cancel_rejected", message: "The run cannot act on cancel." } }),
    }) as Response;
    renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    const message = await screen.findByText(/could not be canceled/);
    expect(message.textContent).toContain("The run cannot act on cancel.");
    expect(message.textContent).toContain("may still be running");
    expect(message.textContent).not.toContain("was canceled");
  });

  it.each([
    ["accepted but still running", async () => ({ ok: true, json: async () => ({ status: "running" }) }) as Response],
    ["unanswered", () => never<Response>()],
  ])("says cancellation is unconfirmed when it is %s", async (_name, pending) => {
    quickDeadline();
    cancel = pending;
    renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    const message = await screen.findByText(/not confirmed/);
    expect(message.textContent).not.toContain("was canceled");
    expect(screen.getByRole("link", { name: "Open the conversion run" }).getAttribute("href")).toBe("/workflows/mm%3Ac1");
  });

  it("resends the same request after a lost reply so the server reattaches", async () => {
    let attempts = 0;
    start = async () => {
      attempts += 1;
      if (attempts === 1) throw new Error("Network connection lost");
      return { ok: true, json: async () => ({ status: "pending", execution: { workflowId: "mm:c1" } }) } as Response;
    };
    result = () => ({ status: "ok", cron: "0 9 * * *", timezone: "UTC" });
    const onConverted = renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));
    expect(await screen.findByText(/Network connection lost/)).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    await waitFor(() => expect(onConverted).toHaveBeenCalledWith("0 9 * * *", "UTC"));
    const [first, second] = calls("/schedule-conversions").map(([, init]) => JSON.parse(String(init?.body)));
    expect(second.requestId).toBe(first.requestId);

    // A later Convert is a new action with a new request id.
    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));
    await waitFor(() => expect(calls("/schedule-conversions")).toHaveLength(3));
    const third = JSON.parse(String(calls("/schedule-conversions")[2]![1]!.body));
    expect(third.requestId).not.toBe(first.requestId);
  });

  it("shows the helper run's current wait while it is pending", async () => {
    result = () => ({
      status: "pending",
      execution: {
        workflowId: "mm:c1",
        state: "awaiting_slot",
        status: "waiting",
        waitingReason: "Waiting for Provider Profile capacity",
      },
    });
    renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    expect(await screen.findByText(/Converting… Awaiting slot: Waiting for Provider Profile capacity\./)).not.toBeNull();
    expect(screen.getByRole("link", { name: "Open the conversion run" }).getAttribute("href")).toBe("/workflows/mm%3Ac1");
  });

  it("stops reading when the result is refused", async () => {
    fetchSpy.mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/schedule-conversions")) return start();
      return { ok: false, status: 404, text: async () => JSON.stringify({ detail: { message: "Workflow not found." } }) } as Response;
    });
    const onConverted = renderField();

    fireEvent.click(screen.getByRole("button", { name: "Convert to cron" }));

    expect(await screen.findByText(/Workflow not found\./)).not.toBeNull();
    expect(calls("/schedule-conversion")).toHaveLength(1);
    expect(onConverted).not.toHaveBeenCalled();
  });

  it("does nothing for blank text", () => {
    render(<ScheduleConversionField executionsEndpoint="/api/executions" timezone="UTC" onConverted={vi.fn()} />);

    expect((screen.getByRole("button", { name: "Convert to cron" }) as HTMLButtonElement).disabled).toBe(true);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});
