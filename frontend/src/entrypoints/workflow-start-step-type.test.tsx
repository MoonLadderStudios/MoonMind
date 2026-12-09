import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
  type MockInstance,
} from "vitest";

import type { BootPayload } from "../boot/parseBootPayload";
import { renderWithClient } from "../utils/test-utils";
import { WorkflowStartPage } from "./workflow-start";

vi.mock("../lib/navigation", () => ({
  navigateTo: vi.fn(),
}));

const mockPayload: BootPayload = {
  page: "workflow-start",
  apiBase: "/api",
  initialData: {
    dashboardConfig: {
      sources: {
        temporal: {
          create: "/api/executions",
          artifactCreate: "/api/artifacts",
        },
        github: {
          branches: "/api/github/branches?repository={repository}",
        },
      },
      system: {
        defaultRepository: "MoonLadderStudios/MoonMind",
        defaultAgentRuntime: "codex_cli",
        defaultTaskModel: "gpt-5.4",
        defaultTaskEffort: "medium",
        defaultPublishMode: "pr",
        defaultProposeTasks: false,
        defaultTaskModelByRuntime: {
          codex_cli: "gpt-5.4",
        },
        defaultTaskEffortByRuntime: {
          codex_cli: "medium",
        },
        supportedAgentRuntimes: ["codex_cli"],
        providerProfiles: {
          list: "/api/v1/provider-profiles",
        },
        presetCatalog: {
          enabled: true,
          list: "/api/presets",
          detail: "/api/presets/{slug}",
          expand: "/api/presets/{slug}:expand",
        },
      },
      features: {
        temporalDashboard: {
          temporalTaskEditing: true,
        },
      },
    },
  },
};

function getStepTypeRadio(step: HTMLElement, label: "Skill" | "Tool" | "Preset") {
  return within(step).getByRole("radio", {
    name: label,
  }) as HTMLInputElement;
}

function selectStepType(step: HTMLElement, label: "Skill" | "Tool" | "Preset") {
  const radio = getStepTypeRadio(step, label);
  fireEvent.click(radio);
}

describe("Task Create Step Type authoring", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: { worker: ["moonspec-orchestrate"] } }),
          } as Response);
        }
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [{ value: "main", label: "main", source: "github" }],
              defaultBranch: "main",
              error: null,
            }),
          } as Response);
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve({ ok: true, json: async () => [] } as Response);
        }
        if (url === "/mcp/tools") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              tools: [
                {
                  name: "example.raw_tool",
                  description: "Raw tool.",
                },
              ],
            }),
          } as Response);
        }
        if (url === "/api/artifacts" && init?.method === "POST") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              artifact_ref: { artifact_id: "art_test_123" },
              upload: {
                mode: "single_put",
                upload_url: "/api/artifacts/art_test_123/content",
                required_headers: {},
              },
            }),
          } as Response);
        }
        if (url === "/api/artifacts/art_test_123/content") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ artifact_id: "art_test_123" }),
          } as Response);
        }
        if (url === "/api/artifacts/art_test_123/complete") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ artifact_id: "art_test_123" }),
          } as Response);
        }
        if (url === "/api/executions") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ workflowId: "wf-123" }),
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [
                {
                  slug: "jira-orchestrate",
                  title: "Jira Orchestrate",
                  description: "Implement a Jira issue.",
                },
              ],
            }),
          } as Response);
        }
        if (url === "/api/presets/jira-orchestrate") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              slug: "jira-orchestrate",
              title: "Jira Orchestrate",
              description: "Implement a Jira issue.",
              inputs: [
                {
                  name: "feature_request",
                  label: "Feature Request",
                  type: "text",
                  required: true,
                },
              ],
              inputSchema: {
                type: "object",
                required: ["feature_request"],
                properties: {
                  feature_request: {
                    type: "string",
                    title: "Feature Request",
                  },
                },
              },
            }),
          } as Response);
        }
        if (url === "/api/presets/jira-orchestrate:expand") {
          const body = JSON.parse(String(init?.body || "{}")) as {
            inputs?: { feature_request?: string };
          };
          const featureRequest = String(
            body.inputs?.feature_request || "the selected Jira issue",
          );
          return Promise.resolve({
            ok: true,
            json: async () => ({
              steps: [
                {
                  id: "tpl:jira-orchestrate:1.0.0:01",
                  title: "Read Jira issue",
                  instructions: `Read ${featureRequest}.`,
                  skill: { id: "jira-implement" },
                },
                {
                  id: "tpl:jira-orchestrate:1.0.0:02",
                  title: "Implement Jira issue",
                  instructions: `Implement ${featureRequest}.`,
                  skill: { id: "moonspec-orchestrate" },
                },
              ],
              appliedTemplate: {
                slug: "jira-orchestrate",
              },
              warnings: [],
            }),
          } as Response);
        }
        return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("shows one Step Type selector and visibly discards incompatible Skill state", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

    const stepType = within(primaryStep).getByRole("group", { name: "Step Type" });
    expect(
      Array.from(stepType.querySelectorAll("label")).map((option) =>
        option.textContent?.trim(),
      ),
    ).toEqual(["Skill", "Tool", "Preset"]);

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(within(primaryStep).getByRole("combobox", { name: /skill/i }), {
      target: { value: "moonspec-orchestrate" },
    });
    fireEvent.change(
      within(primaryStep).getByLabelText("Step 1 Skill Args (optional JSON object)"),
      { target: { value: '{"issueKey":"MM-568"}' } },
    );
    fireEvent.change(within(primaryStep).getByLabelText("Instructions"), {
      target: { value: "Keep these shared instructions." },
    });

    selectStepType(primaryStep, "Tool");

    expect(
      (within(primaryStep).getByLabelText("Step 1 Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Keep these shared instructions.");
    expect(within(primaryStep).getByLabelText("Tool ID")).toBeTruthy();
    expect(within(primaryStep).queryByRole("combobox", { name: /skill/i })).toBeNull();

    selectStepType(primaryStep, "Skill");

    expect(
      (within(primaryStep).getByRole("combobox", { name: /skill/i }) as HTMLInputElement)
        .value,
    ).toBe("");
    expect(
      (
        within(primaryStep).getByLabelText(
          "Step 1 Skill Args (optional JSON object)",
        ) as HTMLTextAreaElement
      ).value,
    ).toBe("");
    expect(fetchSpy).toHaveBeenCalled();
  });

  it("preserves explicit step capabilities when changing Step Type away from Skill", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

    // Add a capability via the always-visible "Add to step" menu while the
    // step is still the default Skill type.
    fireEvent.click(
      within(primaryStep).getByRole("button", { name: "Add to Step 1" }),
    );
    fireEvent.click(
      within(primaryStep).getByRole("menuitem", { name: /Git repository/ }),
    );

    const removeLabel = "Remove Git repository capability from Step 1";
    expect(
      within(primaryStep).getByRole("button", { name: removeLabel }),
    ).toBeTruthy();

    // Changing the step type away from Skill must not clear the step-level
    // explicit capability — only skill id/args are skill-specific.
    selectStepType(primaryStep, "Tool");

    expect(within(primaryStep).queryByRole("combobox", { name: /skill/i })).toBeNull();
    expect(
      within(primaryStep).getByRole("button", { name: removeLabel }),
    ).toBeTruthy();

    // The chip remains removable through the explicit authoring field.
    fireEvent.click(
      within(primaryStep).getByRole("button", { name: removeLabel }),
    );
    expect(
      within(primaryStep).queryByRole("button", { name: removeLabel }),
    ).toBeNull();
  });

  it("clears Preset configuration after changing Step Type without showing the discard warning", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const instructions = within(primaryStep).getByLabelText(
      "Instructions",
    ) as HTMLTextAreaElement;

    fireEvent.change(instructions, {
      target: { value: "Keep these shared instructions." },
    });
    selectStepType(primaryStep, "Preset");

    const presetSelect = within(primaryStep).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-orchestrate" },
    });

    selectStepType(primaryStep, "Tool");

    expect(
      (within(primaryStep).getByLabelText("Step 1 Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Keep these shared instructions.");
    expect(
      screen.queryByText(
        "Preset configuration discarded after changing Step Type. Shared instructions were preserved.",
      ),
    ).toBeNull();

    selectStepType(primaryStep, "Preset");
    expect(
      (within(primaryStep).getByLabelText("Preset Template") as HTMLSelectElement)
        .value,
    ).toBe("");
  });

  it("expands a preset step in place and pushes following steps down", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    fireEvent.click(await screen.findByRole("button", { name: "Add Step" }));
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));

    const firstStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const secondStep = (await screen.findByText("Step 2")).closest(
      "section",
    ) as HTMLElement;
    const thirdStep = (await screen.findByText("Step 3")).closest(
      "section",
    ) as HTMLElement;

    fireEvent.change(within(firstStep).getByLabelText("Instructions"), {
      target: { value: "Keep first manual skill." },
    });
    fireEvent.change(within(thirdStep).getByLabelText("Instructions"), {
      target: { value: "Keep trailing skill." },
    });
    selectStepType(secondStep, "Preset");
    fireEvent.change(
      within(secondStep).getByLabelText("Instructions"),
      {
        target: { value: "the selected Jira issue" },
      },
    );

    const presetSelect = within(secondStep).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-orchestrate" },
    });

    fireEvent.click(within(secondStep).getByRole("button", { name: "Apply" }));

    await screen.findByDisplayValue("Read the selected Jira issue.");
    expect(screen.getByDisplayValue("Implement the selected Jira issue.")).toBeTruthy();
    expect(screen.getByDisplayValue("Keep first manual skill.")).toBeTruthy();
    expect(screen.getByDisplayValue("Keep trailing skill.")).toBeTruthy();
    expect(
      await screen.findByText(/Applied preset 'Jira Orchestrate' \(2 steps\)\./),
    ).toBeTruthy();

    const renderedSteps = Array.from(
      document.querySelectorAll<HTMLElement>(".queue-step-section"),
    );
    expect(renderedSteps).toHaveLength(4);
    const [renderedFirst, renderedSecond, renderedThird, renderedFourth] =
      renderedSteps;
    if (!renderedFirst || !renderedSecond || !renderedThird || !renderedFourth) {
      throw new Error("Expected four rendered steps after preset expansion.");
    }
    expect(
      (within(renderedFirst).getByLabelText("Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Keep first manual skill.");
    expect(
      (within(renderedSecond).getByLabelText("Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Read the selected Jira issue.");
    expect(
      (within(renderedThird).getByLabelText("Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Implement the selected Jira issue.");
    expect(
      (within(renderedFourth).getByLabelText("Instructions") as HTMLTextAreaElement)
        .value,
    ).toBe("Keep trailing skill.");
  });

  it("expands a preset using the latest preset instructions", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-orchestrate" },
    });
    const instructions = within(step).getByLabelText(
      "Instructions",
    );
    fireEvent.change(instructions, { target: { value: "old issue" } });

    fireEvent.change(instructions, { target: { value: "new issue" } });
    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));

    expect(await screen.findByDisplayValue("Read new issue.")).toBeTruthy();
    expect(screen.getByDisplayValue("Implement new issue.")).toBeTruthy();
    expect(screen.queryByDisplayValue("Read old issue.")).toBeNull();

    const expandCalls = fetchSpy.mock.calls.filter(([url]) =>
      String(url).startsWith(
        "/api/presets/jira-orchestrate:expand",
      ),
    );
    expect(expandCalls).toHaveLength(1);
    const body = JSON.parse(String(expandCalls[0]?.[1]?.body || "{}"));
    expect(body.inputs.feature_request).toBe("new issue");
  });

  it("ignores async preset expansion results after the preset step changes", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    let resolveExpand: ((response: Response) => void) | null = null;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (
        (url === "/api/presets/jira-orchestrate:expand")
      ) {
        return new Promise<Response>((resolve) => {
          resolveExpand = resolve;
        });
      }
      return defaultFetch?.(input, init) as ReturnType<typeof window.fetch>;
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-orchestrate" },
    });
    const instructions = within(step).getByLabelText(
      "Instructions",
    );
    fireEvent.change(instructions, { target: { value: "old issue" } });

    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    await waitFor(() => {
      expect(resolveExpand).not.toBeNull();
      expect(presetSelect.disabled).toBe(true);
    });
    fireEvent.change(instructions, { target: { value: "new issue" } });

    const resolve = resolveExpand as ((response: Response) => void) | null;
    if (!resolve) {
      throw new Error("Preset expansion request did not start.");
    }
    resolve({
      ok: true,
      json: async () => ({
        steps: [
          {
            id: "tpl:jira-orchestrate:1.0.0:01",
            title: "Read Jira issue",
            instructions: "Read old issue.",
            skill: { id: "jira-implement" },
          },
        ],
        appliedTemplate: {
          slug: "jira-orchestrate",
          version: "1.0.0",
        },
        warnings: [],
      }),
    } as Response);

    await waitFor(() => {
      expect(presetSelect.disabled).toBe(false);
    });
    expect(screen.queryByDisplayValue("Read old issue.")).toBeNull();
    expect(
      (instructions as HTMLTextAreaElement).value,
    ).toBe("new issue");
  });

});

describe("Compact preset View steps, Apply, and Reapply", () => {
  type ExpandBody = {
    inputs: Record<string, unknown>;
    context: Record<string, unknown>;
    options: Record<string, unknown>;
  };
  let fetchSpy: MockInstance;
  let expandRequests: Array<{ slug: string; body: ExpandBody }>;
  let expandOverride:
    | ((slug: string, body: ExpandBody) => Promise<Response> | null)
    | null;

  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });

  function presetExpansion(slug: string, body: ExpandBody) {
    const repository = String(body.context.repository || "");
    const branch = String(body.context.branch || "default");
    if (slug === "one-step") {
      const target = String(body.inputs.target || "");
      return {
        steps: [
          {
            id: "tpl:one-step:01:aaaa1111",
            title: "Check target",
            type: "tool",
            instructions: `Check ${target}.`,
            tool: { id: "example.raw_tool", inputs: { target } },
          },
        ],
        appliedTemplate: {
          slug,
          presetDigest: "sha256:one",
          inputs: body.inputs,
          stepIds: ["tpl:one-step:01:aaaa1111"],
          appliedAt: "2026-12-09T00:00:00+00:00",
        },
        warnings: [],
      };
    }
    const ids = [
      "tpl:nested-flow:01:bbbb1111",
      "tpl:nested-flow:02:bbbb2222",
      "tpl:nested-flow:03:bbbb3333",
    ];
    return {
      steps: [
        {
          id: ids[0],
          title: `Plan for ${repository}`,
          instructions: `Plan the change in ${repository} on ${branch}.`,
          skill: { id: "moonspec-orchestrate" },
        },
        {
          id: ids[1],
          title: "Lint the change",
          instructions: `Lint the change on ${branch}.`,
          skill: { id: "moonspec-orchestrate" },
          presetProvenance: { source: { slug: "child-checks" }, alias: "quality" },
        },
        {
          id: ids[2],
          title: "Run the raw tool",
          type: "tool",
          tool: { id: "example.raw_tool", inputs: {} },
          presetProvenance: { source: { slug: "child-checks" }, alias: "quality" },
        },
      ],
      appliedTemplate: {
        slug,
        presetDigest: "sha256:nested",
        inputs: body.inputs,
        stepIds: ids,
        appliedAt: `2026-12-09T00:00:0${expandRequests.length}+00:00`,
        authoredPresets: [{ slug, presetDigest: "sha256:nested" }],
      },
      warnings: [],
    };
  }

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    expandRequests = [];
    expandOverride = null;
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve(json({ items: { worker: ["moonspec-orchestrate"] } }));
        }
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve(
            json({ items: [{ value: "main", label: "main" }], defaultBranch: "main", error: null }),
          );
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve(json([]));
        }
        if (url === "/mcp/tools") {
          return Promise.resolve(
            json({ tools: [{ name: "example.raw_tool", description: "Raw tool." }] }),
          );
        }
        if (url === "/api/executions") {
          return Promise.resolve(json({ workflowId: "wf-preset" }));
        }
        if (url === "/api/presets") {
          return Promise.resolve(
            json({
              items: [
                {
                  slug: "one-step",
                  title: "One Step Check",
                  description: "Check one target.",
                  presetDigest: "sha256:one",
                },
                {
                  slug: "nested-flow",
                  title: "Nested Flow",
                  description: "Plan, then run the shared checks.",
                  presetDigest: "sha256:nested",
                },
              ],
            }),
          );
        }
        if (url === "/api/presets/one-step") {
          return Promise.resolve(
            json({
              slug: "one-step",
              title: "One Step Check",
              description: "Check one target.",
              presetDigest: "sha256:one",
              inputs: [],
              inputSchema: {
                type: "object",
                required: ["target"],
                properties: { target: { type: "string", title: "Target" } },
              },
              steps: [{ title: "Check target", type: "tool", tool: { id: "example.raw_tool" } }],
            }),
          );
        }
        if (url === "/api/presets/nested-flow") {
          return Promise.resolve(
            json({
              slug: "nested-flow",
              title: "Nested Flow",
              description: "Plan, then run the shared checks.",
              presetDigest: "sha256:nested",
              inputs: [],
              inputSchema: {},
              steps: [
                { title: "Plan the change", skill: { id: "moonspec-orchestrate" } },
                { kind: "include", slug: "child-checks", alias: "quality" },
              ],
            }),
          );
        }
        const expandMatch = /^\/api\/presets\/([^:]+):expand$/.exec(url);
        if (expandMatch && init?.method === "POST") {
          const slug = expandMatch[1] || "";
          const body = JSON.parse(String(init.body || "{}")) as ExpandBody;
          expandRequests.push({ slug, body });
          const override = expandOverride?.(slug, body);
          return override || Promise.resolve(json(presetExpansion(slug, body)));
        }
        return Promise.resolve(json({}));
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  const renderedSteps = () =>
    Array.from(document.querySelectorAll<HTMLElement>(".queue-step-section"));
  const executionPosts = () =>
    fetchSpy.mock.calls.filter(([url]) => String(url) === "/api/executions");

  async function choosePreset(slug: string): Promise<HTMLElement> {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(presetSelect.options.length).toBeGreaterThan(2));
    fireEvent.change(presetSelect, { target: { value: slug } });
    return step;
  }

  function latestTask(): Record<string, unknown> {
    const body = JSON.parse(String(executionPosts().at(-1)?.[1]?.body || "{}")) as {
      payload?: { task?: Record<string, unknown> };
    };
    return body.payload?.task || {};
  }

  it("keeps a chosen preset as one compact card with its scope and View steps", async () => {
    const step = await choosePreset("nested-flow");

    expect(await within(step).findByText("1 step + 1 nested preset")).toBeTruthy();
    expect(within(step).getByText("Plan, then run the shared checks.")).toBeTruthy();
    expect(within(step).getByRole("button", { name: "View steps" })).toBeTruthy();
    expect(within(step).getByRole("button", { name: "Apply" })).toBeTruthy();
    expect(renderedSteps()).toHaveLength(1);
    expect(expandRequests).toHaveLength(0);
  });

  it("shows the declared outline until inputs are valid, then the backend expansion, without changing the draft", async () => {
    const step = await choosePreset("one-step");
    const viewSteps = within(step).getByRole("button", { name: "View steps" });

    fireEvent.click(viewSteps);
    const outline = await within(step).findByRole("list", { name: "Declared steps" });
    expect(within(outline).getByText("Check target")).toBeTruthy();
    expect(within(step).getByText(/Complete the required inputs to see the generated steps\..*Target/)).toBeTruthy();
    expect(expandRequests).toHaveLength(0);

    fireEvent.change(within(step).getByLabelText(/Target/), {
      target: { value: "src/app" },
    });
    expect(
      await within(step).findByText(/Inputs or workflow context changed/),
    ).toBeTruthy();
    expect(within(step).queryByRole("list", { name: "Declared steps" })).toBeNull();

    fireEvent.click(viewSteps);
    const generated = await within(step).findByRole("list", { name: "Generated steps" });
    expect(within(generated).getByText("Check target")).toBeTruthy();
    expect(within(generated).getByText("Tool · example.raw_tool")).toBeTruthy();
    expect(within(step).getByText(/from definition sha256:one/)).toBeTruthy();
    expect(expandRequests).toHaveLength(1);
    expect(expandRequests[0]?.body.options.preview).toBe(true);
    expect(expandRequests[0]?.body.inputs.target).toBe("src/app");
    expect(expandRequests[0]?.body.context.repository).toBe("MoonLadderStudios/MoonMind");
    expect(viewSteps.getAttribute("aria-expanded")).toBe("true");

    fireEvent.click(viewSteps);
    await waitFor(() =>
      expect(within(step).queryByRole("region", { name: "Preset steps preview" })).toBeNull(),
    );
    expect(viewSteps.getAttribute("aria-expanded")).toBe("false");
    expect(renderedSteps()).toHaveLength(1);
    expect((within(step).getByLabelText("Preset Template") as HTMLSelectElement).value).toBe("one-step");
    expect((within(step).getByLabelText(/Target/) as HTMLInputElement).value).toBe("src/app");
    expect(executionPosts()).toHaveLength(0);
  });

  it("drops a late preview response and invalidates the preview when the context changes", async () => {
    const pending: Array<{ body: ExpandBody; resolve: (response: Response) => void }> = [];
    expandOverride = (_slug, body) =>
      new Promise<Response>((resolve) => pending.push({ body, resolve }));
    const step = await choosePreset("nested-flow");
    const viewSteps = within(step).getByRole("button", { name: "View steps" });

    fireEvent.click(viewSteps);
    await waitFor(() => expect(pending).toHaveLength(1));
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "Other/Repo" },
    });
    fireEvent.click(viewSteps);
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(pending[1]?.body.context.repository).toBe("Other/Repo");

    await act(async () => {
      pending[1]?.resolve(json(presetExpansion("nested-flow", pending[1].body)));
    });
    expect(await within(step).findByText("Plan for Other/Repo")).toBeTruthy();
    await act(async () => {
      pending[0]?.resolve(json(presetExpansion("nested-flow", pending[0].body)));
    });
    expect(within(step).queryByText("Plan for MoonLadderStudios/MoonMind")).toBeNull();
    expect(within(step).getByText("Plan for Other/Repo")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "feature/x" } });
    expect(
      await within(step).findByText(/Inputs or workflow context changed/),
    ).toBeTruthy();
    expect(within(step).queryByText("Plan for Other/Repo")).toBeNull();
    expect(renderedSteps()).toHaveLength(1);
  });

  it("starts an unapplied preset without View steps or Apply, expanding it once at submit", async () => {
    await choosePreset("nested-flow");

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    expect(expandRequests).toHaveLength(1);
    expect(expandRequests[0]?.body.options.preview).toBeUndefined();
    const steps = latestTask().steps as Array<Record<string, unknown>>;
    expect(steps.map((entry) => entry.title)).toEqual([
      "Plan for MoonLadderStudios/MoonMind",
      "Lint the change",
      "Run the raw tool",
    ]);
  });

  it("submits applied steps without expanding them again and keeps their definition evidence", async () => {
    const step = await choosePreset("nested-flow");

    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    expect(await screen.findByText(/Applied preset 'Nested Flow' \(3 steps\)\./)).toBeTruthy();
    expect(renderedSteps()).toHaveLength(3);
    expect(screen.getByText("Preset 'Nested Flow' generated 3 steps in this draft.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    expect(expandRequests).toHaveLength(1);
    const task = latestTask();
    expect((task.steps as Array<Record<string, unknown>>).map((entry) => entry.id)).toEqual([
      "tpl:nested-flow:01:bbbb1111",
      "tpl:nested-flow:02:bbbb2222",
      "tpl:nested-flow:03:bbbb3333",
    ]);
    const applied = (task.appliedStepTemplates as Array<Record<string, unknown>>)[0];
    expect(applied).toMatchObject({
      slug: "nested-flow",
      presetDigest: "sha256:nested",
      authoredPresets: [{ slug: "nested-flow", presetDigest: "sha256:nested" }],
    });
    expect(applied).not.toHaveProperty("boundContext");
    expect(applied).not.toHaveProperty("workflowPublish");
    expect(applied).not.toHaveProperty("stepLocalIds");
  });

  it("refuses stale applied steps after the branch changes and Reapply regenerates them in place", async () => {
    const step = await choosePreset("nested-flow");
    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    await screen.findByText(/Applied preset 'Nested Flow' \(3 steps\)\./);
    fireEvent.change(
      screen.getByDisplayValue("Plan the change in MoonLadderStudios/MoonMind on default."),
      { target: { value: "Plan with my edits." } },
    );

    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "feature/x" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      await screen.findByText(
        "Preset 'Nested Flow' generated its steps for branch (none). Reapply the preset to regenerate them for the current branch, or restore the branch.",
      ),
    ).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Branch")));
    expect(executionPosts()).toHaveLength(0);
    expect(
      await screen.findByText(/The workflow branch changed after this preset was applied/),
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Reapply preset Nested Flow" }));
    const confirm = screen.getByRole("group", { name: "Confirm reapplying Nested Flow" });
    expect(within(confirm).getByText(/Any edits to those generated steps will be replaced\./)).toBeTruthy();
    expect(expandRequests).toHaveLength(1);
    fireEvent.click(within(confirm).getByRole("button", { name: "Replace generated steps" }));

    expect(await screen.findByText(/Reapplied preset 'Nested Flow' \(3 steps\)\./)).toBeTruthy();
    expect(expandRequests).toHaveLength(2);
    expect(expandRequests[1]?.body.context.branch).toBe("feature/x");
    expect(screen.queryByDisplayValue("Plan with my edits.")).toBeNull();
    expect(
      screen.getByDisplayValue("Plan the change in MoonLadderStudios/MoonMind on feature/x."),
    ).toBeTruthy();
    expect(renderedSteps()).toHaveLength(3);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    expect(expandRequests).toHaveLength(2);
    expect(
      (latestTask().appliedStepTemplates as Array<Record<string, unknown>>),
    ).toHaveLength(1);
  });

  it("reapplies one of two identical applications without replacing the other's steps or edits", async () => {
    const first = await choosePreset("nested-flow");
    fireEvent.click(within(first).getByRole("button", { name: "Apply" }));
    await screen.findByText(/Applied preset 'Nested Flow' \(3 steps\)\./);

    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const second = renderedSteps().at(-1) as HTMLElement;
    selectStepType(second, "Preset");
    const presetSelect = within(second).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(presetSelect.options.length).toBeGreaterThan(2));
    fireEvent.change(presetSelect, { target: { value: "nested-flow" } });
    fireEvent.click(within(second).getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(renderedSteps()).toHaveLength(6));
    expect(expandRequests[1]?.body.inputs).toEqual(expandRequests[0]?.body.inputs);
    expect(
      screen.getAllByText("Preset 'Nested Flow' generated 3 steps in this draft."),
    ).toHaveLength(2);

    const generatedPlans = screen.getAllByDisplayValue(
      "Plan the change in MoonLadderStudios/MoonMind on default.",
    );
    expect(generatedPlans).toHaveLength(2);
    fireEvent.change(generatedPlans[1] as HTMLElement, {
      target: { value: "Second application edit." },
    });

    fireEvent.click(screen.getAllByRole("button", { name: "Reapply preset Nested Flow" })[0] as HTMLElement);
    fireEvent.click(
      within(screen.getByRole("group", { name: "Confirm reapplying Nested Flow" })).getByRole(
        "button",
        { name: "Replace generated steps" },
      ),
    );

    expect(await screen.findByText(/Reapplied preset 'Nested Flow' \(3 steps\)\./)).toBeTruthy();
    expect(renderedSteps()).toHaveLength(6);
    expect(screen.getByDisplayValue("Second application edit.")).toBeTruthy();
    expect(
      screen.getAllByDisplayValue("Plan the change in MoonLadderStudios/MoonMind on default."),
    ).toHaveLength(1);
    expect(
      screen.getAllByText("Preset 'Nested Flow' generated 3 steps in this draft."),
    ).toHaveLength(2);
  });

  it("names the failing input or workflow control and keeps authored values", async () => {
    expandOverride = (_slug, body) =>
      Promise.resolve(
        json(
          {
            detail: {
              code: "template_validation_error",
              message: body.options.preview
                ? "Input 'target' is invalid."
                : "Missing required template input 'repository'.",
              errors: [
                body.options.preview
                  ? { path: "preset.inputs.target", message: "Target must be a relative path.", code: "invalid" }
                  : { path: "preset.inputs.repository", message: "Repository is required.", code: "required" },
              ],
            },
          },
          422,
        ),
      );
    const step = await choosePreset("one-step");
    fireEvent.change(await within(step).findByLabelText(/Target/), {
      target: { value: "/absolute" },
    });

    fireEvent.click(within(step).getByRole("button", { name: "View steps" }));
    expect(
      await within(step).findByText(
        "Failed to expand preset: Input 'target' is invalid. Check Target.",
      ),
    ).toBeTruthy();
    expect(await within(step).findByText("Target must be a relative path.")).toBeTruthy();
    expect((within(step).getByLabelText(/Target/) as HTMLInputElement).value).toBe("/absolute");
    expect(renderedSteps()).toHaveLength(1);

    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    expect(
      await within(step).findByText(
        "Failed to expand preset: Missing required template input 'repository'. Check the workflow Repository.",
      ),
    ).toBeTruthy();
    expect((within(step).getByLabelText("Preset Template") as HTMLSelectElement).value).toBe("one-step");
    expect((within(step).getByLabelText(/Target/) as HTMLInputElement).value).toBe("/absolute");
    expect(renderedSteps()).toHaveLength(1);
  });
});
