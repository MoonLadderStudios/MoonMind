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

import handoffs from "../runtime/fixtures/action-submission.json";
import type { BootPayload } from "../boot/parseBootPayload";
import {
  actionCombobox,
  chooseCustomInstructions,
  choosePresetAction,
  chooseSkillAction,
} from "../utils/actionPickerTestUtils";
import { renderWithClient } from "../utils/test-utils";
import { DashboardApp } from "./dashboard-app";
import { WorkflowStartPage } from "./workflow-start";

vi.mock("../lib/navigation", () => ({
  navigateTo: vi.fn(),
}));

const mockPayload = {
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
} satisfies BootPayload;

const savedWorkflowEndpoint = "/api/executions/mm%3Asaved-titles";

function renderSavedSteps(fetchSpy: MockInstance, steps: Array<Record<string, unknown>>) {
  window.history.pushState({}, "Edit Workflow", "/workflows/new?rerunExecutionId=mm%3Asaved-titles&mode=edit");
  const fallback = fetchSpy.getMockImplementation()!;
  fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === `${savedWorkflowEndpoint}?source=temporal`) {
      return Promise.resolve(new Response(JSON.stringify({
        workflowId: "mm:saved-titles",
        runId: "recorded-run",
        workflowType: "MoonMind.UserWorkflow",
        state: "completed",
        actions: { canEditForRerun: true, canRerun: true },
        inputParameters: {
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
          workflow: {
            instructions: "Continue the saved workflow.",
            runtime: { mode: "codex_cli" },
            publish: { mode: "none" },
            steps,
          },
        },
      })));
    }
    return fallback(input, init);
  });
  return renderWithClient(<WorkflowStartPage payload={mockPayload} />);
}

async function submitEditedSteps(fetchSpy: MockInstance) {
  fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));
  const updates = () => fetchSpy.mock.calls.filter(([url]) => String(url) === `${savedWorkflowEndpoint}/update`);
  await waitFor(() => expect(updates()).toHaveLength(1));
  const request = JSON.parse(String(updates()[0]?.[1]?.body)) as {
    parametersPatch: { workflow: { steps: Array<Record<string, unknown>> } };
  };
  return request.parametersPatch.workflow.steps;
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

  it("starts on Custom instructions with one combined Action list and no type selector", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const action = actionCombobox(primaryStep);
    expect(action.value).toBe("");
    expect(action.placeholder).toBe("Custom instructions");
    expect(within(primaryStep).queryByRole("group", { name: "Step Type" })).toBeNull();
    expect(within(primaryStep).queryByRole("radio")).toBeNull();
    expect(within(primaryStep).queryByLabelText("Preset Template")).toBeNull();
    expect(within(primaryStep).queryByLabelText("Search Tools")).toBeNull();
    expect(within(primaryStep).queryByLabelText("Tool ID")).toBeNull();

    fireEvent.pointerDown(action);
    await within(primaryStep).findByRole("option", { name: /^Jira Orchestrate, Preset/ });
    const options = within(primaryStep).getAllByRole("option");
    expect(options.map((option) => option.getAttribute("aria-label"))).toEqual([
      "Custom instructions",
      "Jira Orchestrate, Preset",
      "moonspec-orchestrate, Skill",
    ]);
    expect(options[0]?.getAttribute("aria-selected")).toBe("true");
    expect(options.some((option) => /example\.raw_tool/.test(option.textContent || ""))).toBe(false);
  });

  it("labels each step's Action picker and omits optional step titles", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await screen.findByText("Step 1");
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const second = (await screen.findByText("Step 2")).closest("section") as HTMLElement;

    const pickers = [
      screen.getByRole("combobox", { name: "Step 1 action" }),
      within(second).getByRole("combobox", { name: "Step 2 action" }),
    ];
    const steps = within(screen.getByRole("region", { name: "Steps" }));
    expect(steps.queryAllByText("Title", { selector: "label" })).toHaveLength(0);
    expect(steps.queryAllByPlaceholderText("Optional step title")).toHaveLength(0);
    const ids = pickers.map((element) => element.id);
    expect(new Set(ids).size).toBe(2);
    for (const picker of pickers) {
      // The visible "Action" label stays tied to its own step's picker.
      expect(document.querySelector(`label[for="${picker.id}"]`)?.textContent).toContain("Action");
    }
    expect(within(second).getByRole("button", { name: "Action info for Step 2" })).toBeTruthy();

    await chooseSkillAction(second, "moonspec-orchestrate");
    const badges = document.getElementById(pickers[1]!.getAttribute("aria-describedby") ?? "");
    expect(badges?.textContent).toBe("Skill");
    expect(pickers[0]!.getAttribute("aria-describedby")).toBeNull();
  });

  it("visibly discards incompatible Skill state when the Action changes", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    await chooseSkillAction(primaryStep, "moonspec-orchestrate");
    fireEvent.change(
      within(primaryStep).getByLabelText("Step 1 Skill Args (optional JSON object)"),
      { target: { value: '{"issueKey":"MM-568"}' } },
    );
    fireEvent.change(within(primaryStep).getByLabelText("Instructions"), {
      target: { value: "Keep these shared instructions." },
    });

    await choosePresetAction(primaryStep, "Jira Orchestrate");

    expect(
      (within(primaryStep).getByLabelText("Instructions") as HTMLTextAreaElement).value,
    ).toBe("Keep these shared instructions.");
    expect(within(primaryStep).getByTestId("action-change-notice-0").textContent).toBe(
      "Changing the action removed Skill Args. Instructions, attachments, and step settings were kept.",
    );
    expect(
      within(primaryStep).queryByLabelText("Step 1 Skill Args (optional JSON object)"),
    ).toBeNull();

    await chooseSkillAction(primaryStep, "moonspec-orchestrate");

    expect(actionCombobox(primaryStep).value).toBe("moonspec-orchestrate");
    expect(
      (
        within(primaryStep).getByLabelText(
          "Step 1 Skill Args (optional JSON object)",
        ) as HTMLTextAreaElement
      ).value,
    ).toBe("");
    expect(within(primaryStep).queryByTestId("action-change-notice-0")).toBeNull();
  });

  it("preserves explicit step capabilities when the Action changes", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const primaryStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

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

    // Explicit capabilities are shared step settings, not action-specific.
    await choosePresetAction(primaryStep, "Jira Orchestrate");

    expect(actionCombobox(primaryStep).value).toBe("Jira Orchestrate");
    expect(
      within(primaryStep).getByRole("button", { name: removeLabel }),
    ).toBeTruthy();

    fireEvent.click(
      within(primaryStep).getByRole("button", { name: removeLabel }),
    );
    expect(
      within(primaryStep).queryByRole("button", { name: removeLabel }),
    ).toBeNull();
  });

  it("clears Preset configuration after returning to Custom instructions", async () => {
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
    await choosePresetAction(primaryStep, "Jira Orchestrate");
    expect(within(primaryStep).getByRole("button", { name: "Apply" })).toBeTruthy();

    await chooseCustomInstructions(primaryStep);

    expect(
      (within(primaryStep).getByLabelText("Instructions") as HTMLTextAreaElement).value,
    ).toBe("Keep these shared instructions.");
    expect(actionCombobox(primaryStep).value).toBe("");
    expect(actionCombobox(primaryStep).placeholder).toBe("Custom instructions");
    expect(within(primaryStep).queryByRole("button", { name: "Apply" })).toBeNull();
    // Nothing meaningful was discarded, so no notice is shown.
    expect(within(primaryStep).queryByTestId("action-change-notice-0")).toBeNull();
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
    await choosePresetAction(secondStep, "Jira Orchestrate");
    fireEvent.change(
      within(secondStep).getByLabelText("Instructions"),
      {
        target: { value: "the selected Jira issue" },
      },
    );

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
    await choosePresetAction(step, "Jira Orchestrate");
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
    await choosePresetAction(step, "Jira Orchestrate");
    const instructions = within(step).getByLabelText(
      "Instructions",
    );
    fireEvent.change(instructions, { target: { value: "old issue" } });

    const apply = within(step).getByRole("button", { name: "Apply" });
    fireEvent.click(apply);
    await waitFor(() => {
      expect(resolveExpand).not.toBeNull();
      expect(apply.getAttribute("aria-busy")).toBe("true");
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
      expect(apply.getAttribute("aria-busy")).toBe("false");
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

  const reviewPreset = {
    slug: "review-docs", title: "Review docs", presetDigest: "digest-review",
    inputSchema: { type: "object", required: ["directory"], properties: {
      directory: { type: "string", title: "Directory" },
    } },
  };

  function reviewExpansion(body: ExpandBody) {
    const { directory } = body.inputs;
    const { slug, presetDigest } = reviewPreset;
    const source = { kind: "preset-derived", presetSlug: slug, presetDigest, includePath: [slug] };
    const steps = [
      { id: "tpl:review-docs:01:ba6cf1b9", type: "skill", title: "Review scope",
        instructions: `Review ${directory}.`, skill: { id: "document-health-review", args: { target_scope: directory } }, source },
      { id: "tpl:review-docs:02:ba6cf1b9", type: "tool", title: "List documents",
        instructions: "List documents.", tool: { id: "document.discover", inputs: { directory } }, source },
    ];
    return {
      steps,
      appliedTemplate: {
        slug, presetDigest, inputs: body.inputs, stepIds: steps.map((step) => step.id),
        appliedAt: "2026-12-09T00:00:00+00:00",
      },
      warnings: [],
    };
  }

  function presetExpansion(slug: string, body: ExpandBody) {
    if (slug === "review-docs") return reviewExpansion(body);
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
        if (url === "/api/ui/info") {
          return Promise.resolve(json({
            app: "moonmind", buildId: "action-test", apiBase: "/api",
            features: { workflowList: true, workflowActions: true, workflowLiveUpdates: false },
            ...mockPayload.initialData,
          }));
        }
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve(json({
            items: { worker: ["moonspec-orchestrate", "document-health-review"] },
            legacyItems: [{
              id: "document-health-review", label: "Document health",
              inputSchema: { type: "object", required: ["target_scope"], properties: {
                target_scope: { type: "string", title: "Target scope" },
              } },
            }],
          }));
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
                reviewPreset,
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
        if (url === "/api/presets/review-docs") return Promise.resolve(json(reviewPreset));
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

  const PRESET_TITLES: Record<string, string> = {
    "review-docs": "Review docs",
    "one-step": "One Step Check",
    "nested-flow": "Nested Flow",
  };

  async function choosePreset(slug: string): Promise<HTMLElement> {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    await choosePresetAction(step, PRESET_TITLES[slug] || slug);
    return step;
  }

  function latestTask(): Record<string, unknown> {
    const body = JSON.parse(String(executionPosts().at(-1)?.[1]?.body || "{}")) as {
      payload?: { task?: Record<string, unknown> };
    };
    return body.payload?.task || {};
  }

  it.each([
    ["custom", false], ["skill", false], ["preset", false], ["edited", false],
    ["custom", true], ["preset", true],
  ] as const)(
    "sends the %s Action to execution admission (recurring %s)",
    async (action, scheduled) => {
      const { unmount } = renderWithClient(<DashboardApp payload={{ page: "dashboard", apiBase: "/api" }} />);
      const step = (await screen.findByText("Step 1", {}, { timeout: 5000 })).closest("section")!;
      fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "feature/docs" } });
      fireEvent.change(screen.getByLabelText("Publish Mode"), { target: { value: "none" } });
      if (scheduled) {
        fireEvent.change(screen.getByLabelText("Schedule Mode"), { target: { value: "recurring" } });
        fireEvent.change(screen.getByLabelText("Cron Expression"), { target: { value: "0 8 * * *" } });
      }
      if (action === "custom") {
        fireEvent.change(within(step).getByLabelText("Instructions"), {
          target: { value: "Run the security plan for MM-747." },
        });
      } else if (action === "skill") {
        const picker = actionCombobox(step);
        picker.focus();
        fireEvent.change(picker, { target: { value: "health" } });
        await within(step).findByRole("option", { name: "Document health, Skill" });
        fireEvent.keyDown(picker, { key: "Enter" });
        expect(document.activeElement).toBe(picker);
        fireEvent.change(await within(step).findByLabelText(/Target scope/), { target: { value: "docs/UI" } });
        fireEvent.change(within(step).getByLabelText("Instructions"), { target: { value: "Review docs/UI." } });
      } else {
        await choosePresetAction(step, "Review docs");
        fireEvent.change(await within(step).findByLabelText(/Directory/), { target: { value: "docs/UI" } });
        if (action === "edited") {
          fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
          const scope = await screen.findByLabelText(/Target scope/);
          expect((scope as HTMLInputElement).value).toBe("docs/UI");
          fireEvent.change(scope, { target: { value: "docs/Steps" } });
          fireEvent.change(await screen.findByDisplayValue("Review docs/UI."), {
            target: { value: "Review docs/UI for stale examples." },
          });
        }
      }
      fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
      await waitFor(() => expect(executionPosts()).toHaveLength(1));
      const request = JSON.parse(String(executionPosts()[0]?.[1]?.body));
      // These same payloads drive real admission, stored input and planning in
      // test_api_planning_input_authority.py. Only the request key varies.
      expect(request.type).toBe("task");
      expect(request.payload).toEqual({
        ...handoffs.context,
        task: { ...handoffs.tasks[action], idempotencyKey: expect.any(String) },
        ...(scheduled ? { schedule: handoffs.schedule } : {}),
      });
      if (action === "preset" || action === "edited") {
        expect(expandRequests).toMatchObject([{
          slug: "review-docs",
          body: {
            inputs: { directory: "docs/UI" },
            context: { repository: "MoonLadderStudios/MoonMind", branch: "feature/docs" },
          },
        }]);
      } else {
        expect(expandRequests).toHaveLength(0);
      }
      if (action === "skill") {
        unmount();
        renderSavedSteps(fetchSpy, request.payload.task.steps);
        const reopened = await screen.findByLabelText(/Target scope/);
        expect((reopened as HTMLInputElement).value).toBe("docs/UI");
        expect(actionCombobox(reopened.closest("section")!).value).toBe("Document health");
        const [submitted] = await submitEditedSteps(fetchSpy);
        expect(submitted?.skill).toMatchObject({ id: "document-health-review", inputs: { target_scope: "docs/UI" } });
      }
    },
  );

  it("keeps an edited required input on a later generated Skill", async () => {
    expandOverride = (_slug, body) => {
      const expanded = reviewExpansion(body);
      expanded.steps.reverse();
      expanded.appliedTemplate.stepIds.reverse();
      return Promise.resolve(json(expanded));
    };
    const step = await choosePreset("review-docs");
    fireEvent.change(await within(step).findByLabelText(/Directory/), { target: { value: "docs/UI" } });
    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    const scope = await screen.findByLabelText(/Target scope/);
    fireEvent.change(scope, { target: { value: "docs/Steps" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    const steps = latestTask().steps as Array<{ skill?: { inputs?: unknown; args?: unknown } }>;
    expect(steps[1]?.skill?.inputs ?? steps[1]?.skill?.args).toEqual({ target_scope: "docs/Steps" });
  });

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
    expect(actionCombobox(step).value).toBe("One Step Check");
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

  it.each(["Target", "Branch"])("discards late Start expansion after editing %s and retries with the new draft", async (field) => {
    const step = await choosePreset("one-step");
    const target = await within(step).findByLabelText(/Target/);
    fireEvent.change(target, { target: { value: "src/app" } });
    let resolve!: (response: Response) => void;
    const pending = new Promise<Response>((done) => { resolve = done; });
    expandOverride = () => pending;
    const start = screen.getByRole("button", { name: "Start Workflow" });
    fireEvent.click(start);
    await waitFor(() => expect(expandRequests).toHaveLength(1));

    const control = field === "Target" ? target : screen.getByLabelText("Branch");
    fireEvent.change(control, { target: { value: "feature/docs" } });
    await act(async () => {
      resolve(json(presetExpansion("one-step", expandRequests[0]!.body)));
    });
    await waitFor(() => expect(start.getAttribute("aria-busy")).toBe("false"));
    expect(executionPosts()).toHaveLength(0);
    expect((control as HTMLInputElement).value).toBe("feature/docs");

    expandOverride = null;
    fireEvent.click(start);
    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    expect(expandRequests).toHaveLength(2);
    const expected = field === "Target" ? "feature/docs" : "src/app";
    expect(expandRequests[1]?.body.inputs.target).toBe(expected);
    if (field === "Branch") expect(expandRequests[1]?.body.context.branch).toBe("feature/docs");
    expect(latestTask().steps).toMatchObject([{ tool: { inputs: { target: expected } } }]);
  });

  it("focuses the rejected preset input on Start and submits the correction", async () => {
    const step = await choosePreset("one-step");
    const target = await within(step).findByLabelText(/Target/);
    fireEvent.change(target, { target: { value: "/absolute" } });
    expandOverride = () => Promise.resolve(json({
      detail: {
        code: "template_validation_error",
        message: "Invalid target.",
        errors: [{ path: "preset.inputs.target", message: "Use a relative path.", code: "invalid" }],
      },
    }, 422));
    const start = screen.getByRole("button", { name: "Start Workflow" });
    start.focus();
    fireEvent.click(start);
    await within(step).findByText("Use a relative path.");
    await waitFor(() => expect(document.activeElement).toBe(target));
    expect((target as HTMLInputElement).value).toBe("/absolute");
    expect(executionPosts()).toHaveLength(0);
    expandOverride = null;
    fireEvent.change(target, { target: { value: "src/app" } });
    fireEvent.click(start);
    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    expect(latestTask().steps).toMatchObject([{ tool: { inputs: { target: "src/app" } } }]);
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
    await choosePresetAction(second, "Nested Flow");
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
    expect(actionCombobox(step).value).toBe("One Step Check");
    expect((within(step).getByLabelText(/Target/) as HTMLInputElement).value).toBe("/absolute");
    expect(renderedSteps()).toHaveLength(1);
  });

  it("gives a saved title to the one step Apply generates", async () => {
    renderSavedSteps(fetchSpy, [
      { title: "Check staging", type: "preset", preset: { id: "one-step", inputs: { target: "staging" } } },
    ]);
    const step = (await screen.findByDisplayValue("One Step Check")).closest("section") as HTMLElement;

    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));

    expect(await screen.findByText(/Applied preset 'One Step Check' \(1 steps\)\./)).toBeTruthy();
    expect(await submitEditedSteps(fetchSpy)).toMatchObject([{ title: "Check staging" }]);
  });

  it("keeps a saved title in front of each step a multi-step preset generates at submit", async () => {
    renderSavedSteps(fetchSpy, [
      { title: "Quality pass", type: "preset", preset: { id: "nested-flow" } },
    ]);
    await screen.findByDisplayValue("Nested Flow");

    const steps = await submitEditedSteps(fetchSpy);
    expect(steps.map((entry) => entry.title)).toEqual([
      "Quality pass: Plan for MoonLadderStudios/MoonMind",
      "Quality pass: Lint the change",
      "Quality pass: Run the raw tool",
    ]);
  });
});

describe("Action picker selection and submission", () => {
  let fetchSpy: MockInstance;
  let skillsResponse: () => Promise<Response>;
  let presetDetailOverride: ((slug: string) => Promise<Response> | null) | null;

  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });

  const SKILLS = {
    items: { worker: ["jira", "pr-resolver", "plain-notes"] },
    legacyItems: [
      {
        id: "jira",
        label: "Jira Skill",
        description: "Answer questions about a Jira issue.",
        inputSchema: {
          type: "object",
          required: ["issue_key"],
          properties: {
            issue_key: { type: "string", title: "Issue key" },
            notes: { type: "string", title: "Notes" },
          },
        },
      },
      { id: "pr-resolver", description: "Resolve pull request review feedback." },
      { id: "plain-notes", label: "Plain Notes", description: "Write free-form notes." },
    ],
  };
  const PRESETS = [
    {
      slug: "jira",
      title: "Jira Delivery",
      description: "Implement a Jira issue and open a pull request.",
      tags: ["batch"],
      inputs: [],
      inputSchema: {
        type: "object",
        required: ["issue_key"],
        properties: { issue_key: { type: "string", title: "Issue key" } },
      },
    },
    {
      slug: "docs",
      title: "Docs Refresh",
      description: "Update documentation for a directory.",
      inputs: [],
      inputSchema: {
        type: "object",
        required: ["directory"],
        properties: { directory: { type: "string", title: "Directory" } },
      },
    },
  ];

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    skillsResponse = () => Promise.resolve(json(SKILLS));
    presetDetailOverride = null;
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) return skillsResponse();
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve(json({ items: [{ value: "main", label: "main" }], defaultBranch: "main", error: null }));
        }
        if (url.startsWith("/api/v1/provider-profiles")) return Promise.resolve(json([]));
        if (url === "/mcp/tools") return Promise.resolve(json({ tools: [] }));
        if (url === "/api/executions") return Promise.resolve(json({ workflowId: "wf-action" }));
        if (url === "/api/presets") return Promise.resolve(json({ items: PRESETS }));
        const detail = /^\/api\/presets\/([^:]+)$/.exec(url);
        if (detail) {
          const slug = detail[1] || "";
          const preset = PRESETS.find((item) => item.slug === slug);
          const override = presetDetailOverride?.(slug);
          return override || Promise.resolve(json({
            ...preset,
            steps: [
              { title: "First", skill: { id: "jira" } },
              { title: "Second", skill: { id: "pr-resolver" } },
            ],
          }));
        }
        return Promise.resolve(json({}));
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  const executionPosts = () =>
    fetchSpy.mock.calls.filter(([url]) => String(url) === "/api/executions");
  const latestRequest = () =>
    JSON.parse(String(executionPosts().at(-1)?.[1]?.body || "{}")) as {
      payload: { task: Record<string, unknown> } & Record<string, unknown>;
    };
  const firstStep = async () =>
    (await screen.findByText("Step 1")).closest("section") as HTMLElement;

  it("submits Custom instructions without touching the picker as authored Skill execution", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    const instructions =
      "Fix https://github.com/MoonLadderStudios/MoonMind/issues/5620 and MM-123, then run the security plan.";
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: instructions },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    const { task } = latestRequest().payload;
    expect(actionCombobox(step).getAttribute("data-action-key")).toBe("custom");
    expect(task.instructions).toBe(instructions);
    expect(task.skill).toEqual({ id: "auto", inputs: {} });
    expect(task.tool).toEqual({ type: "skill", name: "auto" });
    for (const key of ["goal", "objective", "preset", "appliedStepTemplates", "steps"]) {
      expect(task).not.toHaveProperty(key);
    }
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url).includes(":expand")),
    ).toBe(false);
  });

  it("lists readable Skill and Preset entries, falling back to the Skill name", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();

    fireEvent.pointerDown(actionCombobox(step));
    await within(step).findByRole("option", { name: /^Jira Delivery, Preset/ });
    expect(
      within(step).getAllByRole("option").map((option) => option.getAttribute("aria-label")),
    ).toEqual([
      "Custom instructions",
      "Docs Refresh, Preset",
      "Jira Delivery, Preset, Batch",
      "Jira Skill, Skill",
      "Plain Notes, Skill",
      "pr-resolver, Skill",
    ]);
    expect(
      within(step).getByRole("option", { name: "pr-resolver, Skill" }).textContent,
    ).toContain("Resolve pull request review feedback.");

    fireEvent.change(actionCombobox(step), { target: { value: "pull request" } });
    expect(
      within(step).getAllByRole("option").map((option) => option.getAttribute("aria-label")),
    ).toEqual(["Jira Delivery, Preset, Batch", "pr-resolver, Skill"]);
    // Searching alone never changes the selected procedure.
    fireEvent.keyDown(actionCombobox(step), { key: "Escape" });
    expect(actionCombobox(step).value).toBe("");
    expect(actionCombobox(step).placeholder).toBe("Custom instructions");
  });

  it("keeps a Skill and a Preset with the same id distinct through submission", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Ship MM-42." },
    });

    await choosePresetAction(step, "Jira Delivery");
    expect(within(step).getByRole("button", { name: "Apply" })).toBeTruthy();
    fireEvent.pointerDown(actionCombobox(step));
    expect(
      within(step).getByRole("option", { name: "Jira Delivery, Preset, Batch" }).getAttribute("aria-selected"),
    ).toBe("true");
    expect(
      within(step).getByRole("option", { name: "Jira Skill, Skill" }).getAttribute("aria-selected"),
    ).toBe("false");
    fireEvent.pointerDown(within(step).getByRole("option", { name: "Jira Skill, Skill" }));

    expect(actionCombobox(step).value).toBe("Jira Skill");
    expect(within(step).queryByRole("button", { name: "Apply" })).toBeNull();
    fireEvent.change(within(step).getByLabelText(/Issue key/), {
      target: { value: "MM-42" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(executionPosts()).toHaveLength(1));
    const { task } = latestRequest().payload;
    expect(task.skill).toMatchObject({ id: "jira", inputs: { issue_key: "MM-42" } });
    expect(task.steps).toMatchObject([{ title: "Jira Skill" }]);
    expect(task).not.toHaveProperty("appliedStepTemplates");
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url).includes(":expand")),
    ).toBe(false);
  });

  it("submits a saved title after Action changes and a catalog refresh", async () => {
    const instructions = "Resolve the open review.";
    const { queryClient } = renderSavedSteps(fetchSpy, [
      { title: "Resolve review", instructions, type: "skill", skill: { id: "jira" } },
    ]);
    const step = await firstStep();
    await waitFor(() => expect(actionCombobox(step).value).toBe("Jira Skill"));
    await choosePresetAction(step, "Docs Refresh");

    skillsResponse = () =>
      Promise.resolve(json({
        ...SKILLS,
        legacyItems: SKILLS.legacyItems.map((item) =>
          item.id === "pr-resolver" ? { ...item, label: "Renamed resolver" } : item,
        ),
      }));
    await act(async () => {
      await queryClient.invalidateQueries();
    });
    await chooseSkillAction(step, "Renamed resolver");
    expect(await submitEditedSteps(fetchSpy)).toMatchObject([
      { title: "Resolve review", instructions, skill: { id: "pr-resolver" } },
    ]);
  });

  it("carries compatible inputs across Action changes and names discarded values", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Keep me." },
    });

    await chooseSkillAction(step, "Jira Skill");
    fireEvent.change(within(step).getByLabelText(/Issue key/), {
      target: { value: "MM-7" },
    });
    await choosePresetAction(step, "Jira Delivery");

    expect((within(step).getByLabelText(/Issue key/) as HTMLInputElement).value).toBe("MM-7");
    expect(within(step).queryByTestId("action-change-notice-0")).toBeNull();

    await choosePresetAction(step, "Docs Refresh");
    expect(within(step).getByTestId("action-change-notice-0").textContent).toBe(
      "Changing the action removed Issue key. Instructions, attachments, and step settings were kept.",
    );
    expect((within(step).getByLabelText(/Directory/) as HTMLInputElement).value).toBe("");
    expect((within(step).getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe("Keep me.");
  });

  it("carries a preset-generated Skill step's inputs into a compatible Action", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/presets/docs:expand") {
        return Promise.resolve(json({
          steps: [
            {
              id: "tpl:docs:01",
              title: "Look up the issue",
              instructions: "Read the issue.",
              skill: { id: "jira", inputs: { issue_key: "MM-9" } },
            },
          ],
          appliedTemplate: { slug: "docs", stepIds: ["tpl:docs:01"] },
          warnings: [],
        }));
      }
      return defaultFetch?.(input, init) as ReturnType<typeof window.fetch>;
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    await choosePresetAction(step, "Docs Refresh");
    fireEvent.change(within(step).getByLabelText(/Directory/), {
      target: { value: "docs" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Apply" }));
    expect(await screen.findByDisplayValue("Read the issue.")).toBeTruthy();

    const generated = await firstStep();
    expect(actionCombobox(generated).value).toBe("Jira Skill");
    await choosePresetAction(generated, "Jira Delivery");

    expect((within(generated).getByLabelText(/Issue key/) as HTMLInputElement).value).toBe("MM-9");
    expect(within(generated).queryByTestId("action-change-notice-0")).toBeNull();
  });

  it("ignores a stale preset detail response after a newer selection", async () => {
    const pending: Record<string, (response: Response) => void> = {};
    presetDetailOverride = (slug) =>
      new Promise<Response>((resolve) => {
        pending[slug] = resolve;
      });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();

    await choosePresetAction(step, "Jira Delivery");
    await waitFor(() => expect(pending.jira).toBeTruthy());
    await choosePresetAction(step, "Docs Refresh");
    await waitFor(() => expect(pending.docs).toBeTruthy());

    await act(async () => {
      pending.docs?.(json({ ...PRESETS[1], steps: [{ title: "Only", skill: { id: "jira" } }] }));
    });
    expect(await within(step).findByText("1 step")).toBeTruthy();
    await act(async () => {
      pending.jira?.(json({
        ...PRESETS[0],
        steps: [
          { title: "First", skill: { id: "jira" } },
          { title: "Second", skill: { id: "jira" } },
        ],
      }));
    });

    expect(actionCombobox(step).value).toBe("Docs Refresh");
    expect(within(step).getByText("1 step")).toBeTruthy();
    expect(within(step).queryByText("2 steps")).toBeNull();
    expect(within(step).getByLabelText(/Directory/)).toBeTruthy();
  });

  it("keeps a selected Skill that leaves the catalog instead of falling back to Custom instructions", async () => {
    const { queryClient } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    await chooseSkillAction(step, "Jira Skill");
    fireEvent.change(within(step).getByLabelText(/Issue key/), {
      target: { value: "MM-9" },
    });

    skillsResponse = () =>
      Promise.resolve(json({
        items: { worker: ["pr-resolver"] },
        legacyItems: SKILLS.legacyItems.filter((item) => item.id === "pr-resolver"),
      }));
    await act(async () => {
      await queryClient.invalidateQueries();
    });

    expect(await within(step).findByTestId("skill-definition-unavailable-0")).toBeTruthy();
    expect(actionCombobox(step).value).toBe("jira");
    expect(actionCombobox(step).getAttribute("data-action-key")).toBe("skill:jira");
    expect(within(step).getByText("Unavailable")).toBeTruthy();
  });

  it("explains loading and failed catalogs in the list without clearing entered data", async () => {
    let failSkills!: () => void;
    skillsResponse = () =>
      new Promise<Response>((resolve) => {
        failSkills = () => resolve(json({ detail: "unavailable" }, 503));
      });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Still here." },
    });

    fireEvent.pointerDown(actionCombobox(step));
    expect(await within(step).findByText(/Loading Skills/)).toBeTruthy();
    await act(async () => {
      failSkills();
    });
    expect(
      await within(step).findByText(
        "Skills could not be loaded. Custom instructions and any loaded entries remain available.",
      ),
    ).toBeTruthy();
    expect(within(step).getByRole("option", { name: "Custom instructions" })).toBeTruthy();
    expect(within(step).getByRole("option", { name: /^Docs Refresh, Preset/ })).toBeTruthy();
    expect((within(step).getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe("Still here.");
    expect(actionCombobox(step).getAttribute("data-action-key")).toBe("custom");
  });

  it("renders selected Skills through the shared input renderer", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = await firstStep();

    await chooseSkillAction(step, "Plain Notes");
    expect(within(step).getByTestId("skill-schema-fallback-0").textContent).toContain(
      "This Skill does not publish structured input fields.",
    );

    await chooseSkillAction(step, "Jira Skill");
    expect(within(step).getByLabelText(/Issue key/)).toBeTruthy();
    expect(within(step).queryByLabelText(/Notes/)).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(step).getByLabelText(/Notes/)).toBeTruthy();
    // Repository, branch, and publication keep their workflow-level owners.
    expect(within(step).queryByLabelText("Repository")).toBeNull();
    expect(within(step).queryByLabelText("Publish Mode")).toBeNull();
  });
});
