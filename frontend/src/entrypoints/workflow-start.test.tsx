import { createAssessmentEnvironment, type AssessmentProjectSnapshot } from "../lib/assessmentProjects";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
  type MockInstance,
} from "vitest";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import profileFirstFixture from "../runtime/fixtures/profile-first-authoring.json";
import presetSelectionFixtures from "../runtime/fixtures/model-selection-preset-save.json";
import type { BootPayload } from "../boot/parseBootPayload";
import type { components } from "../generated/openapi";
import { navigateTo } from "../lib/navigation";
import { PROVIDER_PROFILE_EXECUTION_QUERY_KEY } from "../lib/sharedQueryKeys";
import { requestWorkflowStartRouteChange } from "../lib/workflowStartRouteGuard";
import {
  buildTemporalSubmissionDraftFromExecution,
} from "../lib/temporalTaskEditing";
import { renderWithClient } from "../utils/test-utils";
import { routeFetch } from "../utils/fetchRouter";
import {
  buildCapabilityChips,
  CAPABILITY_CATALOG,
  capabilityChipProvenanceLabel,
  OMNIGENT_READINESS_REFRESH_MS,
  buildEditParametersPatch,
  omnigentReadinessRefetchInterval,
  deriveExplicitWorkflowTitle,
  deriveRuntimeCommandPreview,
  resolveDefaultProviderProfileId,
  resolveLoadedProviderProfileId,
  workflowStartFormSnapshot,
  WorkflowStartPage,
} from "./workflow-start";

describe("shared harness command preview", () => {
  it("keeps the authored command pending the selected harness", () => {
    const instructions = "/review\nCheck the selected changes.";
    const preview = deriveRuntimeCommandPreview({
      instructions,
      runtime: "omnigent",
      sourcePath: "objective.instructions",
      config: { runtimes: { omnigent: { recognitionMode: "selected_harness" } } },
      storedRuntimeCommand: undefined,
    });
    expect(preview?.rawInstructions).toBe(instructions);
    expect(preview?.recognitionMode).toBe("selected_harness");
    expect(preview?.requiresRuntimeRecognition).toBe(true);
    expect(preview?.messageSeverity).toBe("info");
    expect(preview?.description).toContain("selected harness");
  });
});

vi.mock("../lib/navigation", () => ({
  navigateTo: vi.fn(),
}));

describe("workflowStartFormSnapshot", () => {
  it("distinguishes selected radio and checkbox options that share a group name", () => {
    const form = document.createElement("form");
    form.innerHTML = `
      <input type="radio" name="color" value="red" checked />
      <input type="radio" name="color" value="blue" />
      <input type="checkbox" name="flags" value="dry-run" checked />
      <input type="checkbox" name="flags" value="publish" />
    `;

    const initial = workflowStartFormSnapshot(form);
    const red = form.querySelector('input[value="red"]');
    const blue = form.querySelector('input[value="blue"]');
    const dryRun = form.querySelector('input[value="dry-run"]');
    const publish = form.querySelector('input[value="publish"]');
    if (
      !(red instanceof HTMLInputElement) ||
      !(blue instanceof HTMLInputElement) ||
      !(dryRun instanceof HTMLInputElement) ||
      !(publish instanceof HTMLInputElement)
    ) {
      throw new Error("Expected test inputs to exist");
    }

    red.checked = false;
    blue.checked = true;
    expect(workflowStartFormSnapshot(form)).not.toBe(initial);

    red.checked = true;
    blue.checked = false;
    dryRun.checked = false;
    publish.checked = true;
    expect(workflowStartFormSnapshot(form)).not.toBe(initial);
  });
});

describe("deriveExplicitWorkflowTitle", () => {
  it("MM-1129 uses remaining title budget after line breaks", () => {
    expect(
      deriveExplicitWorkflowTitle(
        "Implement this Jira issue:\nMM-1129 titles should include description text.",
      ),
    ).toBe(
      "Implement this Jira issue: MM-1129 titles should include description text.",
    );
  });

  it("MM-1129 bounds normalization for large instruction sources", () => {
    const title = deriveExplicitWorkflowTitle(
      `Implement this Jira issue ${Array.from(
        { length: 1000 },
        (_, index) => `token-${index}`,
      ).join(" ")}`,
    );

    expect(title).toBeDefined();
    expect(title).toHaveLength(151);
    expect(title).not.toContain("token-999");
  });
});

function renderWorkflowStartPage(payload: BootPayload) {
  return renderWithClient(
    <MemoryRouter initialEntries={[`${window.location.pathname}${window.location.search}`]}>
      <WorkflowStartPage payload={payload} />
    </MemoryRouter>,
  );
}

describe("buildEditParametersPatch", () => {
  const editWorkflow = { instructions: "Ship it.", runtime: { mode: "codex_cli" } };

  it("drops the old provider and connection when the repository changes", () => {
    const submittedRepository = {
      provider: "git",
      repository: { name: "octo/other" },
      branch: { name: "main" },
    };
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-repo-change",
        inputParameters: {
          repository: {
            provider: "lore",
            connectionRef: "studio-lore",
            repository: { name: "studio/game" },
            branch: { name: "trunk" },
          },
          branch: "trunk",
          workflow: { ...editWorkflow, git: { branch: "trunk" } },
        },
      },
      submittedPayload: { repository: submittedRepository, task: editWorkflow },
      submittedWorkflow: editWorkflow,
    });

    expect(patch.repository).toEqual(submittedRepository);
    expect(patch.branch).toBeNull();
    expect(patch.workflow).not.toHaveProperty("git");
    expect(patch.workflow).toMatchObject({ instructions: "Ship it." });
  });

  it("removes the inherited repository when edit/rerun clears the source to scratch", () => {
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-to-scratch",
        repository: "octo/repo",
        inputParameters: {
          repository: {
            provider: "git",
            connectionRef: "repository-connection:git-default",
            repository: { name: "octo/repo" },
            branch: { name: "main" },
          },
          branch: "main",
          publishMode: "pr",
          workflow: {
            ...editWorkflow,
            git: { branch: "main" },
            publish: { mode: "pr" },
          },
        },
      },
      submittedPayload: {
        publishMode: "none",
        task: { ...editWorkflow, publish: { mode: "none" } },
      },
      submittedWorkflow: { ...editWorkflow, publish: { mode: "none" } },
    });

    expect(patch.repository).toBeNull();
    expect(patch.branch).toBeNull();
    expect(patch.publishMode).toBe("none");
    expect(patch.workflow).not.toHaveProperty("git");
    expect(patch.workflow).toMatchObject({
      instructions: "Ship it.",
      publish: { mode: "none" },
    });
  });

  it('#4636 keeps unchanged strict selection diagnostics separate from authored runtime', () => {
    const runtime = { mode: 'codex_cli', modelTier: 2, tierFallback: 'strict' };
    const patch = buildEditParametersPatch({ submittedPayload: { task: { instructions: 'Unrelated edit', runtime } }, submittedWorkflow: { instructions: 'Unrelated edit', runtime }, execution: { workflowId: 'issue-4636', workflowType: 'MoonMind.UserWorkflow', inputParameters: { workflow: { instructions: 'Work', runtime }, modelTier: 2, tierFallback: 'strict', model: 'tier-model', effort: 'high', requestedModel: null } } });
    expect(patch.model).toBe('tier-model');
    expect(patch.effort).toBe('high');
    expect(patch.workflow).toMatchObject({ runtime });
  });

  it("uses submitted runtime fields as authoritative when canonical edit metadata is cleared", () => {
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-runtime-clear",
        inputParameters: {
          targetRuntime: "codex_cli",
          model: "gpt-5.4",
          requestedModel: "gpt-5.4",
          resolvedModel: "gpt-5.4",
          effort: "high",
          profileId: "profile:codex-default",
          workflow: {
            instructions: "Keep the objective.",
            runtime: {
              mode: "codex_cli",
              model: "gpt-5.4",
              effort: "high",
              profileId: "profile:codex-default",
            },
          },
        },
      },
      submittedPayload: {
        targetRuntime: "codex_cli",
        task: {
          instructions: "Keep the objective.",
          runtime: {
            mode: "codex_cli",
          },
        },
      },
      submittedWorkflow: {
        instructions: "Keep the objective.",
        runtime: {
          mode: "codex_cli",
        },
      },
    });

    expect(patch).toMatchObject({
      targetRuntime: "codex_cli",
      model: null,
      requestedModel: null,
      resolvedModel: null,
      effort: null,
      profileId: null,
      workflow: {
        runtime: {
          mode: "codex_cli",
        },
      },
    });
    expect(patch.workflow).not.toMatchObject({
      runtime: {
        model: "gpt-5.4",
        effort: "high",
        profileId: "profile:codex-default",
      },
    });
  });

  it("clears inherited rag/followUpRetrieval when the submission omits them", () => {
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-retrieval-clear",
        inputParameters: {
          rag: { collections: ["repo"], required: true },
          followUpRetrieval: { enabled: true, collections: ["repo"] },
          workflow: { instructions: "Keep going.", runtime: { mode: "codex_cli" } },
        },
      },
      submittedPayload: {
        task: { instructions: "Keep going.", runtime: { mode: "codex_cli" } },
      },
      submittedWorkflow: {
        instructions: "Keep going.",
        runtime: { mode: "codex_cli" },
      },
    });

    // The operator disabled retrieval authoring, so the inherited authority must
    // not silently persist through the edit patch.
    expect("rag" in patch).toBe(false);
    expect("followUpRetrieval" in patch).toBe(false);
  });

  it("strips retired rag/followUpRetrieval even when the submission carries them", () => {
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-retrieval-keep",
        inputParameters: {
          rag: { collections: ["repo"] },
          workflow: { instructions: "Keep going.", runtime: { mode: "codex_cli" } },
        },
      },
      submittedPayload: {
        rag: { collections: ["docs"] },
        followUpRetrieval: { enabled: true, collections: ["docs"] },
        task: { instructions: "Keep going.", runtime: { mode: "codex_cli" } },
      },
      submittedWorkflow: {
        instructions: "Keep going.",
        runtime: { mode: "codex_cli" },
      },
    });

    // Retired (#4105): neither inherited nor submitted retrieval authority may
    // reach a new submission.
    expect("rag" in patch).toBe(false);
    expect("followUpRetrieval" in patch).toBe(false);
  });

  it("strips retired follow-up fields from a historical canonical workflow", () => {
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:edit-retired-follow-up-fields",
        inputParameters: {
          workflow: {
            instructions: "Keep going.",
            runtime: { mode: "codex_cli" },
            proposeTasks: true,
            propose_tasks: true,
            proposalPolicy: { enabled: true },
            proposal_policy: { enabled: true },
          },
        },
      },
      submittedPayload: {
        workflow: {
          instructions: "Keep going.",
          runtime: { mode: "codex_cli" },
        },
      },
      submittedWorkflow: {
        instructions: "Keep going.",
        runtime: { mode: "codex_cli" },
      },
    });

    expect(patch.workflow).toMatchObject({
      instructions: "Keep going.",
      runtime: { mode: "codex_cli" },
    });
    expect(patch.workflow).not.toHaveProperty("proposeTasks");
    expect(patch.workflow).not.toHaveProperty("propose_tasks");
    expect(patch.workflow).not.toHaveProperty("proposalPolicy");
    expect(patch.workflow).not.toHaveProperty("proposal_policy");
  });
});

describe("MoonLadderStudios/MoonMind#2619 buildEditParametersPatch source intent", () => {
  const recordedMergeAutomation = {
    workflowId: "mm:merge-off",
    inputParameters: {
      publishMode: "pr",
      mergeAutomation: { enabled: true },
      workflow: {
        instructions: "Ship it.",
        mergeAutomation: { enabled: true },
        publish: { mode: "pr", mergeAutomation: { enabled: true } },
      },
    },
  };

  it("states a turned-off merge automation instead of inheriting the recorded switch", () => {
    const submittedWorkflow = { instructions: "Ship it.", publish: { mode: "pr" } };
    const patch = buildEditParametersPatch({
      execution: recordedMergeAutomation,
      submittedPayload: { publishMode: "pr", task: submittedWorkflow },
      submittedWorkflow,
    });

    expect(patch.mergeAutomation).toEqual({ enabled: false });
    const workflow = patch.workflow as Record<string, unknown>;
    expect(workflow).not.toHaveProperty("mergeAutomation");
    expect(workflow.publish).toEqual({ mode: "pr" });
  });

  it("keeps merge automation the edit still requests", () => {
    const submittedWorkflow = { instructions: "Ship it.", publish: { mode: "pr" } };
    const patch = buildEditParametersPatch({
      execution: recordedMergeAutomation,
      submittedPayload: {
        publishMode: "pr",
        mergeAutomation: { enabled: true },
        task: submittedWorkflow,
      },
      submittedWorkflow,
    });

    expect(patch.mergeAutomation).toEqual({ enabled: true });
  });

  it("restates the workspace source for re-admission instead of the recorded spec", () => {
    const submittedWorkflow = { instructions: "Read it." };
    const patch = buildEditParametersPatch({
      execution: {
        workflowId: "mm:anonymous-off",
        inputParameters: {
          repository: "octo/public",
          workspace: { workspaceSource: { kind: "repository", accessMode: "anonymous" } },
          workspaceSpec: { workspaceSource: { kind: "repository", accessMode: "anonymous" } },
          workflow: submittedWorkflow,
        },
      },
      submittedPayload: { repository: "octo/public", workspace: null, task: submittedWorkflow },
      submittedWorkflow,
    });

    expect(patch.workspace).toBeNull();
    expect(patch).not.toHaveProperty("workspaceSpec");
  });
});

describe("WorkflowStartPage loading placeholders", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState(
      {},
      "Task Edit",
      "/workflows/new?rerunExecutionId=mm%3Aloading-draft&mode=edit",
    );
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/executions/mm%3Aloading-draft")) {
        return new Promise(() => {}) as Promise<Response>;
      }
      if (url.startsWith("/api/workflows/skills")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: { worker: [] }, legacyItems: [] }),
        } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({
          ok: true,
          json: async () => [],
        } as Response);
      }
      return Promise.resolve({
        ok: true,
        json: async () => ({}),
      } as Response);
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("renders a create-flow placeholder while loading an editable execution draft", () => {
    const dashboardConfig = {
      ...mockDashboardConfig,
      features: {
        temporalDashboard: {
          temporalTaskEditing: true,
        },
      },
    };

    renderWorkflowStartPage({
          ...mockPayload,
          initialData: {
            dashboardConfig,
          },
        });

    expect(screen.queryByText("Repository scanners · Unverified")).toBeNull();
    expect(screen.getByRole("heading", { name: "Edit Workflow" })).toBeTruthy();
    expect(screen.getByText("Workflow start editable draft loading placeholder").closest('[role="status"]')).toBeTruthy();
    expect(screen.getByTestId("loading-placeholder-form-controls")).toBeTruthy();
  });
});

describe("WorkflowStartPage workflow list display modes", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState({}, "Create Workflow", "/workflows/new");
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation((input: RequestInfo | URL) => {
      const url = input instanceof Request ? input.url : String(input);
      if (url.startsWith("/api/executions?")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [
              {
                workflowId: "mm:create-sidebar",
                title: "Sidebar workflow",
                status: "completed",
              },
            ],
          }),
        } as Response);
      }
      if (url.startsWith("/api/workflows/skills")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: { worker: [] }, legacyItems: [] }),
        } as Response);
      }
      if (url.includes("/api/v1/provider-profiles")) {
        return Promise.resolve({
          ok: true,
          json: async () => [],
        } as Response);
      }
      return Promise.resolve({
        ok: true,
        json: async () => ({}),
      } as Response);
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("renders Create without a workflow list in hidden mode", () => {
    renderWorkflowStartPage({
          ...mockPayload,
          initialData: {
            ...(mockPayload.initialData as Record<string, unknown>),
            workflowListDisplayMode: "hidden",
          },
        });

    expect(screen.getByRole("button", { name: "Start Workflow" })).toBeTruthy();
    expect(screen.queryByRole("complementary", { name: "Workflow navigation" })).toBeNull();
  });

  it("renders Create with the workflow list as a sidebar in sidebar mode", async () => {
    renderWorkflowStartPage({
          ...mockPayload,
          initialData: {
            ...(mockPayload.initialData as Record<string, unknown>),
            workflowListDisplayMode: "sidebar",
          },
        });

    const sidebar = await screen.findByRole("complementary", { name: "Workflow navigation" });
    expect((await within(sidebar).findByRole("link", { name: /Sidebar workflow/i })).getAttribute("href")).toBe(
      "/workflows/mm%3Acreate-sidebar?source=temporal",
    );
    expect(screen.getByRole("button", { name: "Start Workflow" })).toBeTruthy();
  });

  it("keeps Create form state mounted when toggling between sidebar and hidden modes", async () => {
    const view = renderWorkflowStartPage({
          ...mockPayload,
          initialData: {
            ...(mockPayload.initialData as Record<string, unknown>),
            workflowListDisplayMode: "sidebar",
          },
        });

    expect(await screen.findByRole("complementary", { name: "Workflow navigation" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Preserve this draft while toggling the list." },
    });

    view.rerender(
      <MemoryRouter initialEntries={["/workflows/new"]}>
        <WorkflowStartPage
          payload={{
            ...mockPayload,
            initialData: {
              ...(mockPayload.initialData as Record<string, unknown>),
              workflowListDisplayMode: "hidden",
            },
          }}
        />
      </MemoryRouter>,
    );

    expect(screen.queryByRole("complementary", { name: "Workflow navigation" })).toBeNull();
    expect((screen.getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe(
      "Preserve this draft while toggling the list.",
    );
    expect(document.querySelector(".workflow-start-workspace")?.getAttribute("data-sidebar-collapsed")).toBe("true");
  });

  it("guards ordinary dashboard links when the Create draft has changed", async () => {
    renderWorkflowStartPage({ ...mockPayload, initialData: { ...(mockPayload.initialData as Record<string, unknown>), workflowListDisplayMode: "hidden" } });
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep this draft before leaving." } });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    const link = document.createElement("a");
    link.href = "/settings";
    document.body.appendChild(link);
    expect(link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }))).toBe(false);
    expect(confirmSpy).toHaveBeenCalledWith("Leave Create? Unsaved workflow draft changes may be lost.");
    link.remove();
    confirmSpy.mockRestore();
  });

  it("confirms an accepted click only once when the router listener runs after Create", async () => {
    renderWorkflowStartPage({ ...mockPayload, initialData: { ...(mockPayload.initialData as Record<string, unknown>), workflowListDisplayMode: "hidden" } });
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep this draft before leaving." } });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    const link = document.createElement("a");
    link.href = "/settings/instance#assessment-authorizations";
    document.body.appendChild(link);
    const router = (event: MouseEvent) => {
      if (event.target !== link) return;
      expect(requestWorkflowStartRouteChange(link.href, event)).toBe(true);
      event.preventDefault();
    };
    document.addEventListener("click", router);
    try {
      link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
      expect(confirmSpy).toHaveBeenCalledTimes(1);
    } finally {
      document.removeEventListener("click", router);
      link.remove();
      confirmSpy.mockRestore();
    }
  });

  it("does not guard hash-only links or navigation canceled by a local handler", () => {
    renderWorkflowStartPage({ ...mockPayload, initialData: { ...(mockPayload.initialData as Record<string, unknown>), workflowListDisplayMode: "hidden" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep this draft." } });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    const hashLink = document.createElement("a");
    hashLink.href = "#details";
    document.body.appendChild(hashLink);
    hashLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    const canceledLink = document.createElement("a");
    canceledLink.href = "/settings";
    canceledLink.addEventListener("click", (event) => event.preventDefault());
    document.body.appendChild(canceledLink);
    canceledLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(confirmSpy).not.toHaveBeenCalled();
    hashLink.remove();
    canceledLink.remove();
    confirmSpy.mockRestore();
  });

  it("does not prompt twice when a component route guard already approved the link", () => {
    renderWorkflowStartPage({ ...mockPayload, initialData: { ...(mockPayload.initialData as Record<string, unknown>), workflowListDisplayMode: "hidden" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep this draft." } });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    expect(requestWorkflowStartRouteChange("/workflows/example")).toBe(true);
    const link = document.createElement("a");
    link.href = "/workflows/example";
    document.body.appendChild(link);
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    link.remove();
    confirmSpy.mockRestore();
  });

  it("registers browser-exit protection only after the Create draft changes", async () => {
    renderWorkflowStartPage({ ...mockPayload, initialData: { ...(mockPayload.initialData as Record<string, unknown>), workflowListDisplayMode: "hidden" } });
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    expect(window.dispatchEvent(new Event("beforeunload", { cancelable: true }))).toBe(true);
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Protect this browser exit." } });
    expect(window.dispatchEvent(new Event("beforeunload", { cancelable: true }))).toBe(false);
  });
});

const mockDashboardConfig = {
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
      claude_code: "claude-opus-4-7",
    },
    defaultTaskEffortByRuntime: {
      codex_cli: "medium",
      claude_code: "low",
    },
    supportedAgentRuntimes: ["omnigent", "codex_cli", "claude_code"],
    // Server-owned runtime-provider target catalog
    // (MoonLadderStudios/MoonMind#3833): the promoted generic Codex row is the
    // default for new work, the legacy profile-bound row is retired for new
    // work, and the direct runtimes stay labeled compatibility paths.
    runtimeTargetCatalog: {
      policyVersion: "moonmind.omnigent-runtime-provider-rollout/v1",
      policyGeneration: 1,
      defaultRuntimeId: "omnigent",
      targets: [
        {
          targetId: "codex.generic-omnigent",
          label: "Codex via generic Omnigent",
          runtimeId: "omnigent",
          harnessId: "codex-native",
          executionRealizerRef: "generic-omnigent-host@1",
          pathClass: "generic_omnigent",
          rolloutState: "new_work_default",
          rolloutGeneration: 1,
          policyVersion: "moonmind.omnigent-runtime-provider-rollout/v1",
          policyGeneration: 1,
          defaultEligible: true,
          explicitSelectionAllowed: true,
          compatibilityPath: false,
        },
        {
          targetId: "codex.legacy-profile-bound-omnigent",
          label: "Codex via legacy profile-bound Omnigent",
          runtimeId: "omnigent",
          harnessId: "codex-native",
          executionRealizerRef: "codex-profile-bound@1",
          pathClass: "legacy_profile_bound_omnigent",
          rolloutState: "retired_for_new_work",
          rolloutGeneration: 1,
          policyVersion: "moonmind.omnigent-runtime-provider-rollout/v1",
          policyGeneration: 1,
          defaultEligible: false,
          explicitSelectionAllowed: false,
          compatibilityPath: true,
        },
        {
          targetId: "codex.direct",
          label: "Direct Codex compatibility",
          runtimeId: "codex_cli",
          harnessId: null,
          executionRealizerRef: null,
          pathClass: "direct_compatibility",
          rolloutState: "direct_compatibility_only",
          rolloutGeneration: 1,
          policyVersion: "moonmind.omnigent-runtime-provider-rollout/v1",
          policyGeneration: 1,
          defaultEligible: false,
          explicitSelectionAllowed: true,
          compatibilityPath: true,
        },
        {
          targetId: "claude.direct",
          label: "Direct Claude compatibility",
          runtimeId: "claude_code",
          harnessId: null,
          executionRealizerRef: null,
          pathClass: "direct_compatibility",
          rolloutState: "direct_compatibility_only",
          rolloutGeneration: 1,
          policyVersion: "moonmind.omnigent-runtime-provider-rollout/v1",
          policyGeneration: 1,
          defaultEligible: false,
          explicitSelectionAllowed: true,
          compatibilityPath: true,
        },
      ],
    },
    providerProfiles: {
      list: "/api/v1/provider-profiles",
    },
    presetCatalog: {
      enabled: true,
      templateSaveEnabled: true,
      list: "/api/presets",
      detail: "/api/presets/{slug}",
      expand: "/api/presets/{slug}:expand",
      saveFromWorkflow: "/api/presets/save-from-workflow",
    },
  },
  features: {
    temporalDashboard: {
      temporalTaskEditing: true,
    },
  },
};

const mockPayload: BootPayload = {
  page: "workflow-start",
  apiBase: "/api",
  initialData: {
    dashboardConfig: mockDashboardConfig,
  },
};

function defaultBranchOptionsResponse(): Response {
  return {
    ok: true,
    json: async () => ({
      items: [{ value: "main", label: "main", source: "github" }],
      defaultBranch: "main",
      error: null,
    }),
  } as Response;
}

const readyOmnigentCatalog = {
  schemaVersion: "moonmind.omnigent-codex-readiness.v2",
  runtimeId: "omnigent",
  displayName: "Omnigent",
  agentKind: "external",
  agentId: "omnigent",
  harness: "codex-native",
  available: true,
  defaultExecutionProfileRef: "omnigent-codex-default",
  executionProfiles: [{
    ref: "omnigent-codex-default",
    displayName: "Codex default",
    available: true,
    launchPolicies: [{ ref: "on-demand-v1", displayName: "On-demand Docker", hostMode: "on_demand_docker", isDefault: true }],
    gateReasons: [],
  }],
  eligibleProviderProfiles: [{ profileId: "oauth-1", label: "Codex OAuth", providerId: "openai", runtimeId: "codex_cli", busy: false }],
  ineligibleProviderProfiles: [],
  hostModes: ["on_demand_docker"],
  gateReasons: [],
  compatibilityDiagnostics: {},
  admissionReadiness: {},
} satisfies components["schemas"]["OmnigentCodexCatalogReadiness"];
const readyAgentProfiles = [{
  profileId: "team-codex",
  displayName: "Team Codex",
  state: "active",
  activeVersion: 1,
  defaultForRuntime: true,
  versions: [{
    version: 1,
    digest: `sha256:${"a".repeat(64)}`,
    document: {
      execution: {
        defaultExecutionProfileRef: "omnigent-codex-default",
      },
    },
    validationResult: { ready: true },
  }],
}];

describe("MoonLadderStudios/MoonMind#3451 Omnigent readiness", () => {
  let fetchSpy: MockInstance;
  let readinessRequests: number;

  beforeEach(() => {
    window.history.pushState({}, "Create Workflow", "/workflows/new");
    readinessRequests = 0;
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        return Promise.resolve({
          ok: true,
          json: async () => ({
            schemaVersion: "moonmind.omnigent-codex-readiness.v2",
            runtimeId: "omnigent",
            displayName: "Omnigent",
            available: false,
            eligibleProviderProfiles: [],
            gateReasons: [{
              code: "no_eligible_codex_oauth_profile",
              message: "Connect and validate a Codex OAuth Provider Profile.",
              remediationHref: "/settings#provider-profiles",
            }],
          }),
        } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({ ok: true, json: async () => [] } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });
  });

  afterEach(() => fetchSpy.mockRestore());

  function omnigentPayload(): BootPayload {
    return {
      ...mockPayload,
      initialData: {
        dashboardConfig: {
          ...mockDashboardConfig,
          system: {
            ...mockDashboardConfig.system,
            supportedAgentRuntimes: ["omnigent", "codex_cli", "claude_code"],
            defaultAgentRuntime: "omnigent",
            omnigentExecutionCatalog: {
              profiles: [{ ref: "omnigent-codex-default", displayName: "Codex default", defaultPolicyRef: "on-demand-v1", providerRuntime: "codex_cli" }],
              policies: [{ ref: "on-demand-v1", displayName: "On-demand v1", hostMode: "on_demand_docker" }],
            },
          },
        },
      },
    } as BootPayload;
  }


  it.each([false, true])("replays OpenCode Profile authoring with competing defaults (explicit: %s)", async (explicit) => {
    const payload = structuredClone(omnigentPayload());
    const config = (payload.initialData as { dashboardConfig: typeof mockDashboardConfig }).dashboardConfig;
    const catalog = config.system.runtimeTargetCatalog!;
    const legacy = { ...catalog.targets[1]!, rolloutState: "new_work_default", defaultEligible: true, explicitSelectionAllowed: true };
    const generic = { ...catalog.targets[0]!, targetId: "opencode.generic-omnigent", harnessId: "opencode-native", executionRealizerRef: "generic-omnigent-host@1", label: "OpenCode via generic Omnigent" };
    catalog.targets = explicit ? [generic, legacy] : [legacy, generic];
    config.system.defaultAgentRuntime = "omnigent";
    const codex = { ...profileFirstFixture.provider, profile_id: "codex-personal", account_label: "Codex Personal", runtime_id: "codex_cli", provider_id: "openai", is_default: false,
      execution_selection: { ...profileFirstFixture.provider.execution_selection, profileId: "team-codex", providerProfileRef: "codex-personal", harnessId: "codex-native", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } };
    let inventoryState: "ready" | "unavailable" | "missing" = "ready";
    let finishConfigurations: (value: Response) => void = () => {};
    const delayedConfigurations = new Promise<Response>((resolve) => { finishConfigurations = resolve; });
    let finishReadiness: (value: Response) => void = () => {};
    const delayedReadiness = new Promise<Response>((resolve) => { finishReadiness = resolve; });
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, () => inventoryState === "missing" ? [codex] : [codex, { ...profileFirstFixture.provider, launch_ready: inventoryState === "ready" }]],
      [/^\/api\/omnigent\/agent-profiles$/, delayedConfigurations],
      [/^\/api\/omnigent\/execution-readiness$/, delayedReadiness],
      [/^\/api\/omnigent\/codex-catalog-readiness$/, readyOmnigentCatalog],
      [(url, init) => url === "/api/executions" && init?.method === "POST", { workflowId: "mm:profile-first" }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));
    const { queryClient } = renderWorkflowStartPage(payload);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("opencode-go"));
    const harness = screen.getByLabelText("Harness") as HTMLSelectElement;
    expect(harness.selectedOptions[0]?.textContent).toBe("OpenCode");
    expect(screen.queryByLabelText("Runtime")).toBeNull();
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(within(profile).queryByRole("option", { name: /Codex Personal/ })).toBeNull();
    expect(screen.queryByText(/through Omnigent/)).toBeNull();
    expect(screen.queryByLabelText("Target")).toBeNull();
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Loading execution configuration for this Profile/)).toBeTruthy();
    await act(async () => { finishConfigurations({ ok: true, json: async () => [readyAgentProfiles[0], profileFirstFixture.configuration] } as Response); });
    await waitFor(() => expect(screen.queryByText(/Loading execution configuration for this Profile/)).toBeNull());
    if (explicit) {
      // A deliberate Harness change keeps the incompatible Profile recoverable
      // instead of choosing another account, and switching back restores it.
      // The defaulted Profile is unconfigured, so the Harness's sole Profile
      // follows. An explicitly chosen Profile stays recoverable instead.
      fireEvent.change(harness, { target: { value: "codex_cli" } });
      await waitFor(() => expect(profile.value).toBe("codex-personal"));
      expect(within(profile).queryByRole("option", { name: /OpenCode Go/ })).toBeNull();
      fireEvent.change(profile, { target: { value: "codex-personal" } });
      expect(harness.value).toBe("codex_cli");
      expect(profile.value).toBe("codex-personal");
      fireEvent.change(harness, { target: { value: "opencode" } });
      expect(profile.value).toBe("");
      expect(screen.getByText(/Choose a OpenCode Provider Profile\. The previous Provider Profile returns/)).toBeTruthy();
      expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
      fireEvent.change(harness, { target: { value: "codex_cli" } });
      expect(profile.value).toBe("codex-personal");
      fireEvent.change(harness, { target: { value: "opencode" } });
      fireEvent.change(profile, { target: { value: "opencode-go" } });
      expect(harness.value).toBe("opencode");
    }
    // A delayed discovery response carries a newer version and Codex rollout
    // metadata. It must not advance or relabel the Profile's pinned selection.
    await act(async () => { finishReadiness({ ok: true, json: async () => ({ executionTargets: [{
      ref: "profile-opencode-native@4", agentProfileRef: { ...profileFirstFixture.provider.execution_selection, version: 4 },
      harnessId: "codex-native", rolloutState: "new_work_default", available: true,
      compatibleProviderProfiles: [], policies: ["opencode-on-demand@1"], gateReasons: [],
    }] }) } as Response); });
    expect(harness.selectedOptions[0]?.textContent).toBe("OpenCode");
    expect(profile.value).toBe("opencode-go");
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(screen.queryByLabelText("Execution target")).toBeNull();
    // Hiding advanced options must preserve the same ordinary selection.
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: profileFirstFixture.request.payload.task.instructions } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith("/workflows/mm%3Aprofile-first?source=temporal"));
    const call = fetchSpy.mock.calls.find(([url, init]) => String(url) === "/api/executions" && init?.method === "POST");
    const request = JSON.parse(String(call?.[1]?.body));
    expect(request.payload.task.runtime).toEqual(profileFirstFixture.request.payload.task.runtime);
    expect(request.payload.targetRuntime).toBe(profileFirstFixture.request.payload.targetRuntime);
    expect(request.payload.requestedTargetId).toBeUndefined();
    expect(request.payload.agentProfile).toBeUndefined();
    inventoryState = "unavailable";
    await act(async () => { await queryClient.invalidateQueries({ queryKey: PROVIDER_PROFILE_EXECUTION_QUERY_KEY }); });
    expect(profile.value).toBe("opencode-go");
    await waitFor(() => expect(profile.selectedOptions[0]?.textContent).toContain("Needs setup"));
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
    inventoryState = "missing";
    await act(async () => { await queryClient.invalidateQueries({ queryKey: PROVIDER_PROFILE_EXECUTION_QUERY_KEY }); });
    expect(profile.value).toBe("opencode-go");
    await waitFor(() => expect(profile.selectedOptions[0]?.textContent).toContain("replacement required"));
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("polls recoverable readiness gates and stops after recovery", () => {
    const endpointStartingReason = {
      code: "bridge_endpoint_not_ready",
      message: "The configured Omnigent endpoint is starting.",
      remediationHref: "/settings#omnigent",
    };
    const startingCatalog = {
      ...readyOmnigentCatalog,
      available: false,
      executionProfiles: readyOmnigentCatalog.executionProfiles.map((profile) => ({
        ...profile,
        available: false,
        gateReasons: [endpointStartingReason],
      })),
      gateReasons: [endpointStartingReason],
    };

    expect(omnigentReadinessRefetchInterval(startingCatalog)).toBe(
      OMNIGENT_READINESS_REFRESH_MS,
    );
    expect(omnigentReadinessRefetchInterval(readyOmnigentCatalog)).toBe(false);
    const endpointUnconfiguredReason = {
      code: "bridge_endpoint_unavailable",
      message: "Configure the selected Omnigent endpoint.",
      remediationHref: "/settings#omnigent",
    };
    expect(omnigentReadinessRefetchInterval({
      ...startingCatalog,
      gateReasons: [endpointUnconfiguredReason],
      executionProfiles: startingCatalog.executionProfiles.map((profile) => ({
        ...profile,
        gateReasons: [endpointUnconfiguredReason],
      })),
    })).toBe(false);
    expect(omnigentReadinessRefetchInterval({
      ...startingCatalog,
      gateReasons: [
        endpointStartingReason,
        {
          code: "rollout_gate_disabled",
          message: "Enable the Omnigent runtime rollout gate.",
          remediationHref: "/settings#omnigent",
        },
      ],
      executionProfiles: startingCatalog.executionProfiles.map((profile) => ({
        ...profile,
        gateReasons: [
          endpointStartingReason,
          {
            code: "rollout_gate_disabled",
            message: "Enable the Omnigent runtime rollout gate.",
            remediationHref: "/settings#omnigent",
          },
        ],
      })),
    })).toBe(false);
  });

  it("polls a recoverable selected target when another target is available", () => {
    const selectedTargetRef = "omnigent-claude-busy";
    const catalog = {
      ...readyOmnigentCatalog,
      available: true,
      executionProfiles: [
        ...readyOmnigentCatalog.executionProfiles,
        {
          ref: selectedTargetRef,
          displayName: "Claude busy",
          available: false,
          launchPolicies: [],
          gateReasons: [{
            code: "profile_capacity_unavailable",
            message: "The selected Provider Profile is busy.",
            remediationHref: "/settings#omnigent",
          }],
        },
      ],
    };

    expect(omnigentReadinessRefetchInterval(catalog, {
      executionTargetRef: selectedTargetRef,
    })).toBe(OMNIGENT_READINESS_REFRESH_MS);
  });

  it("automatically clears a transient endpoint startup gate", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        const endpointStartingReason = {
          code: "bridge_endpoint_not_ready",
          message: "The configured Omnigent endpoint is starting.",
          remediationHref: "/settings#omnigent",
        };
        const body = readinessRequests === 1
          ? {
              ...readyOmnigentCatalog,
              available: false,
              executionProfiles: readyOmnigentCatalog.executionProfiles.map(
                (profile) => ({
                  ...profile,
                  available: false,
                  gateReasons: [endpointStartingReason],
                }),
              ),
              gateReasons: [endpointStartingReason],
            }
          : readyOmnigentCatalog;
        return Promise.resolve({ ok: true, json: async () => body } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({ ok: true, json: async () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());

    expect((await screen.findAllByText(/endpoint is starting/)).length).toBeGreaterThan(0);
    await waitFor(
      () => expect(readinessRequests).toBeGreaterThanOrEqual(2),
      { timeout: OMNIGENT_READINESS_REFRESH_MS + 1_500 },
    );
    await waitFor(() => {
      expect(screen.queryAllByText(/endpoint is starting/)).toHaveLength(0);
      expect(
        screen.queryByText(/Omnigent cannot be submitted/),
      ).toBeNull();
    });
  });

  it("keeps an unready runtime selectable and explicitly revalidates stale readiness", async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/agent-profiles$/, readyAgentProfiles],
      [/^\/api\/v1\/provider-profiles/, () => [{
        profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth",
        execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" },
      }]],
    ], (_url, init, input) => originalFetch(input, init)));
    renderWorkflowStartPage(omnigentPayload());

    const option = await screen.findByRole("option", {
      name: "Codex CLI",
    });
    expect((option as HTMLOptionElement).disabled).toBe(false);
    expect(await screen.findByText(/Connect and validate a Codex OAuth Provider Profile/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Refresh readiness" }));
    await waitFor(() => expect(readinessRequests).toBe(2));
  });

  it("keeps Zen and Go Profiles visible during a readiness service outage", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        // Runtime readiness is independent of configured Profile inventory.
        return Promise.resolve({
          ok: false,
          status: 503,
          statusText: "Service Unavailable",
          json: async () => ({ detail: "readiness unavailable" }),
        } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        // The ordinary profile request still succeeds, so it cannot be the
        // query that reports the failure.
        return Promise.resolve({ ok: true, json: async () => [
          { profile_id: "zen", account_label: "OpenCode Zen", is_default: true },
          { profile_id: "go", account_label: "OpenCode Go" },
        ] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());

    expect(await screen.findByRole("option", { name: "OpenCode Zen (Default)" })).toBeTruthy();
    expect(screen.getByRole("option", { name: "OpenCode Go" })).toBeTruthy();
    expect(screen.queryByText("Failed to load provider profiles.")).toBeNull();
    expect(
      screen.queryByText(/No launch-ready Provider Profiles are configured/),
    ).toBeNull();
  });

  it("keeps a busy Omnigent Profile submittable so the workflow waits for it", async () => {
    vi.mocked(navigateTo).mockClear();
    const payload = {
      ...mockPayload,
      initialData: {
        dashboardConfig: {
          ...mockDashboardConfig,
          system: {
            ...mockDashboardConfig.system,
            omnigentExecutionCatalog: {
              profiles: [{ ref: "omnigent-codex-default", displayName: "Codex default", defaultPolicyRef: "on-demand-v1", providerRuntime: "codex_cli" }],
              policies: [{ ref: "on-demand-v1", hostMode: "on_demand_docker" }],
            },
          },
        },
      },
    } as BootPayload;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, {
        schemaVersion: "moonmind.omnigent-codex-readiness.v2",
        runtimeId: "omnigent",
        displayName: "Omnigent",
        available: true,
        defaultExecutionProfileRef: "omnigent-codex-default",
        executionProfiles: [{
          ref: "omnigent-codex-default",
          displayName: "Codex default",
          available: true,
          launchPolicies: [{ ref: "on-demand-v1", displayName: "On-demand Docker", hostMode: "on_demand_docker", isDefault: true }],
          gateReasons: [],
        }],
        eligibleProviderProfiles: [{ profileId: "oauth-1", label: "Codex OAuth", providerId: "openai", runtimeId: "codex_cli", busy: true }],
        ineligibleProviderProfiles: [],
        gateReasons: [],
      }],
      [/^\/api\/omnigent\/agent-profiles$/, readyAgentProfiles],
      [/^\/api\/v1\/provider-profiles/, () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }]],
      [(url, init) => url === "/api/executions" && init?.method === "POST", { workflowId: "mm:omnigent-queued" }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(payload);
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });

    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Queue behind the running Codex workflow." } });

    expect(await screen.findByText(/Provider Profile is busy\. This workflow will wait for it/)).toBeTruthy();
    expect(screen.queryByText(/does not support queued waiting/)).toBeNull();
    expect(screen.queryByText(/Omnigent cannot be submitted/)).toBeNull();
    expect(screen.queryByLabelText("Workflow model tier intent")).toBeNull();
    expect(screen.getByLabelText("Workflow Model")).toBeTruthy();
    expect(document.querySelector('[name="hostId"], [name*="volume"], [name*="token"]')).toBeNull();
    const startButton = screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement;
    expect(startButton.disabled).toBe(false);
    fireEvent.click(startButton);

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith("/workflows/mm%3Aomnigent-queued?source=temporal"));
    const createCall = fetchSpy.mock.calls.find(([url, options]) => String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST");
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload).toMatchObject({
      targetRuntime: "omnigent",
      task: { runtime: { mode: "omnigent", profileId: "oauth-1" } },
    });
  });

  it("revalidates and submits only canonical Omnigent intent before opening Workflow Detail", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        return Promise.resolve({ ok: true, json: async () => readyOmnigentCatalog } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({ ok: true, json: async () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url === "/api/executions" && init?.method === "POST") {
        return Promise.resolve({ ok: true, json: async () => ({ workflowId: "mm:omnigent-created" }) } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    const harness = await screen.findByLabelText("Harness") as HTMLSelectElement;
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });
    await waitFor(() => expect(harness.value).toBe("codex_cli"));
    // Ordinary authoring shows Harness and Provider Profile only. Backend is
    // implicit Omnigent, never a combined primary option.
    expect(screen.queryByLabelText("Runtime")).toBeNull();
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(within(harness).queryByRole("option", { name: /Omnigent|Direct/ })).toBeNull();
    expect(document.querySelector("[data-backend-summary]")).toBeNull();
    harness.focus();
    expect(document.activeElement).toBe(harness);
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Exercise the Omnigent submit boundary." } });

    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (advancedToggle.checked) fireEvent.click(advancedToggle);
    }
    expect(screen.queryByLabelText("Execution target")).toBeNull();
    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }
    expect(screen.queryByLabelText("Execution target")).toBeNull();
    expect(screen.getByLabelText("Host policy")).toBeTruthy();
    // This exact Profile has a usable shared route; the retained direct row
    // serves other configurations, so it adds no choice for this account.
    expect(screen.queryByLabelText("Backend")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith("/workflows/mm%3Aomnigent-created?source=temporal"));
    expect(readinessRequests).toBeGreaterThanOrEqual(2);
    const createCall = fetchSpy.mock.calls.find(([url, options]) => String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST");
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload).toMatchObject({
      targetRuntime: "omnigent",
      task: { runtime: { mode: "omnigent", profileId: "oauth-1" } },
    });
    expect(request.payload.agentProfile).toBeUndefined();
    expect(request.payload.omnigent).toBeUndefined();
    expect(JSON.stringify(request)).not.toMatch(/hostId|volume|credential|registrationToken|image|network|mount/i);
  });

  it("submits the selected Profile without waiting for another catalog refresh", async () => {
    vi.mocked(navigateTo).mockClear();
    const staleDigest = `sha256:${"c".repeat(64)}`;
    const currentDigest = `sha256:${"d".repeat(64)}`;
    const submitDigest = `sha256:${"e".repeat(64)}`;
    const genericProfiles = [{
      profileId: "omnigent-opencode-default",
      displayName: "OpenCode via Omnigent",
      state: "active",
      activeVersion: 197,
      defaultForRuntime: true,
      versions: [{
        version: 197,
        digest: staleDigest,
        document: {
          schemaVersion: "moonmind.omnigent-agent-profile.v2",
          execution: {
            defaultExecutionProfileRef: "omnigent-opencode-default@197",
          },
        },
        validationResult: { ready: true },
      }],
    }];
    const genericReadiness = {
      schemaVersion: "moonmind.omnigent-execution-readiness.v3",
      runtimeId: "omnigent",
      displayName: "Omnigent",
      executionTargets: [{
        ref: "omnigent-opencode-default@201",
        harnessId: "opencode-native",
        agentProfileRef: {
          profileId: "omnigent-opencode-default",
          version: 201,
          digest: currentDigest,
        },
        available: true,
        supportTier: "experimental",
        compatibleProviderProfiles: [{
          profileId: "opencode-1",
          label: "OpenCode Go",
          providerId: "opencode-go",
          runtimeId: "opencode",
        }],
        compatibleHostClasses: ["omnigent-opencode@1"],
        policies: ["omnigent-on-demand@1"],
        models: ["opencode-go/test-model"],
        gateReasons: [],
      }],
    };
    const submitReadiness = {
      ...genericReadiness,
      executionTargets: [{
        ...genericReadiness.executionTargets[0],
        ref: "omnigent-opencode-default@202",
        agentProfileRef: {
          profileId: "omnigent-opencode-default",
          version: 202,
          digest: submitDigest,
        },
      }],
    };
    let genericReadinessRequests = 0;

    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        return Promise.resolve({ ok: true, json: async () => readyOmnigentCatalog } as Response);
      }
      if (url === "/api/omnigent/execution-readiness") {
        genericReadinessRequests += 1;
        return Promise.resolve({
          ok: true,
          json: async () => genericReadinessRequests > 1
            ? submitReadiness
            : genericReadiness,
        } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => genericProfiles } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({
          ok: true,
          json: async () => [{
            profile_id: "opencode-1",
            account_label: "OpenCode Go",
            provider_id: "opencode-go",
            runtime_id: "opencode",
            execution_selection: { profileId: "omnigent-opencode-default", harnessId: "opencode-native", version: 197, digest: staleDigest, launchPolicyRef: "omnigent-on-demand@1" },
          }],
        } as Response);
      }
      if (url === "/api/executions" && init?.method === "POST") {
        return Promise.resolve({ ok: true, json: async () => ({ workflowId: "mm:opencode-created" }) } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), {
      target: { value: "opencode-1" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Read the repository through OpenCode." },
    });
    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }
    await waitFor(() => expect((screen.getByLabelText("Harness") as HTMLSelectElement).value).toBe("opencode"));
    expect(screen.queryByText(/through Omnigent/)).toBeNull();
    expect(screen.queryByLabelText("Execution target")).toBeNull();
    const startButton = screen.getByRole("button", { name: "Start Workflow" });
    await waitFor(() => expect((startButton as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(startButton);

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith(
      "/workflows/mm%3Aopencode-created?source=temporal",
    ));
    const createCall = fetchSpy.mock.calls.find(([url, options]) =>
      String(url) === "/api/executions" &&
      (options as RequestInit | undefined)?.method === "POST",
    );
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload.task.runtime.profileId).toBe("opencode-1");
    expect(request.payload.task.runtime.executionConfiguration).toEqual({
      profileId: "omnigent-opencode-default", version: 197, digest: staleDigest,
    });
    expect(request.payload.agentProfile).toBeUndefined();
    expect(request.payload.omnigent).toBeUndefined();
    expect(genericReadinessRequests).toBe(1);
  });

  it("names the Runtime family when no Profile is configured", async () => {
    const digest = `sha256:${"e".repeat(64)}`;
    const genericProfiles = [{
      profileId: "omnigent-opencode-default",
      displayName: "OpenCode via Omnigent",
      state: "active",
      activeVersion: 1,
      defaultForRuntime: true,
      versions: [{
        version: 1,
        digest,
        // Production-authored v2 profiles do not carry the legacy execution
        // profile metadata that previously made the empty-state label fall
        // back to Codex CLI.
        document: {
          schemaVersion: "moonmind.omnigent-agent-profile.v2",
          harness: { id: "opencode-native" },
        },
        validationResult: { ready: true },
      }],
    }];
    const genericReadiness = {
      schemaVersion: "moonmind.omnigent-execution-readiness.v3",
      runtimeId: "omnigent",
      displayName: "Omnigent",
      executionTargets: [{
        ref: "omnigent-opencode-default@1",
        harnessId: "opencode-native",
        agentProfileRef: {
          profileId: "omnigent-opencode-default",
          version: 1,
          digest,
        },
        available: false,
        supportTier: "experimental",
        compatibleProviderProfiles: [],
        compatibleHostClasses: [],
        policies: ["omnigent-on-demand@1"],
        models: [],
        gateReasons: [{
          code: "compatible_provider_profile_unavailable",
          message: "Connect and validate a compatible Provider Profile.",
        }],
      }],
    };

    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, readyOmnigentCatalog],
      [/^\/api\/omnigent\/execution-readiness$/, genericReadiness],
      [/^\/api\/omnigent\/agent-profiles$/, genericProfiles],
      [/^\/api\/v1\/provider-profiles/, []],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(omnigentPayload());

    expect(await screen.findByText(
      "No Profiles are configured for Omnigent. Configure one in Settings before starting this workflow.",
    )).toBeTruthy();
    expect(screen.queryByText(/configured for Codex CLI/)).toBeNull();
  });

  it("resolves advanced execution from the selected Profile", async () => {
    const payload = omnigentPayload();
    const initialData = payload.initialData as {
      dashboardConfig: { system: Record<string, unknown> };
    };
    initialData.dashboardConfig.system.omnigentExecutionCatalog = {
      profiles: [
        {
          ref: "omnigent-codex-default",
          displayName: "Codex default",
          defaultPolicyRef: "on-demand-v1",
          providerRuntime: "codex_cli",
        },
        {
          ref: "omnigent-claude-default",
          displayName: "Claude default",
          defaultPolicyRef: "claude-on-demand-v1",
          providerRuntime: "claude_code",
        },
      ],
      policies: [
        {
          ref: "on-demand-v1",
          displayName: "Codex on-demand",
          hostMode: "on_demand_docker",
        },
        {
          ref: "claude-on-demand-v1",
          displayName: "Claude on-demand",
          hostMode: "on_demand_docker",
        },
      ],
    };
    const catalog = {
      ...readyOmnigentCatalog,
      executionProfiles: [
        ...readyOmnigentCatalog.executionProfiles,
        {
          ref: "omnigent-claude-default",
          displayName: "Claude default",
          available: true,
          launchPolicies: [{
            ref: "claude-on-demand-v1",
            displayName: "Claude on-demand",
            hostMode: "on_demand_docker",
            isDefault: true,
          }],
          gateReasons: [],
        },
      ],
    };
    const profiles = [
      readyAgentProfiles[0],
      {
        profileId: "team-claude",
        displayName: "Team Claude",
        state: "active",
        activeVersion: 1,
        defaultForRuntime: false,
        versions: [{
          version: 1,
          digest: `sha256:${"b".repeat(64)}`,
          document: {
            execution: {
              defaultExecutionProfileRef: "omnigent-claude-default",
            },
          },
          validationResult: { ready: true },
        }],
      },
    ];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, catalog],
      [/^\/api\/omnigent\/agent-profiles$/, profiles],
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "oauth-1", account_label: "Codex", is_default: true, execution_selection: { profileId: "team-codex", launchPolicyRef: "on-demand-v1" } },
        { profile_id: "claude-1", account_label: "Claude", execution_selection: { profileId: "team-claude", launchPolicyRef: "claude-on-demand-v1" } },
      ]],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(payload);
    {
      const advancedToggle = await screen.findByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }
    await waitFor(() => {
      expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value)
        .toBe("oauth-1");
      expect((screen.getByLabelText("Host policy") as HTMLSelectElement).value)
        .toBe("on-demand-v1");
    });

    fireEvent.change(screen.getByLabelText("Provider Profile"), {
      target: { value: "claude-1" },
    });

    await waitFor(() => {
      expect((screen.getByLabelText("Host policy") as HTMLSelectElement).value)
        .toBe("claude-on-demand-v1");
    });
  });

  it("submits an imported remediation draft through the ordinary create boundary", async () => {
    const draft = {
      source: "remediation",
      schemaVersion: 1,
      createdAt: new Date().toISOString(),
      target: {
        workflowId: "mm:target-3623",
        runId: "run-target-3623",
        state: "failed",
        stepSelectors: [{
          logicalStepId: "run-tests",
          checkpointRef: "artifact://checkpoint/run-tests",
        }],
      },
      repository: "MoonLadderStudios/MoonMind",
      branch: "main",
      startingBranch: "main",
      workBranch: "remediation/mm-3623",
      publishMode: "pr",
      executionProfileRef: "omnigent-codex-default",
      launchPolicyRef: "on-demand-v1",
      contextRetrieval: {
        initial: { collections: ["docs"], allowStale: false, required: true },
        followUp: {
          enabled: true,
          required: false,
          collections: ["docs"],
          budgetPreset: "balanced",
          topK: 8,
          maxContextTokens: 8192,
          maxQueries: 12,
          latencyMs: 5000,
          maxLifetimeSeconds: 900,
          overlayPolicy: "include",
          staleOverlayAllowed: false,
          fallbackAllowed: false,
        },
      },
      runtime: { mode: "omnigent" },
      agentProfile: {
        profileId: "team-codex",
        version: 1,
        providerProfileRef: "oauth-1",
      },
      instructions: "Repair the pinned test failure.",
      remediation: {
        target: {
          workflowId: "mm:target-3623",
          runId: "run-target-3623",
          stepSelectors: [{
            logicalStepId: "run-tests",
            checkpointRef: "artifact://checkpoint/run-tests",
          }],
        },
        mode: "snapshot_then_follow",
        authorityMode: "approval_gated",
        actionPolicyRef: "admin_healer_default",
        evidencePolicy: { includeStepLedger: true },
        approvalPolicy: { requiredForHighRisk: true },
        lockPolicy: { targetMutationLock: true },
        verificationPolicy: { verifyAppliedActions: true },
        checkpointBranchPolicy: {
          actionKind: "checkpoint_branch.create_from_remediation_context",
          runtimeContextPolicy: "fresh_agent_run",
          workspacePolicy: "apply_previous_execution_diff_to_clean_baseline",
          gitWorkBranch: "remediation/mm-3623",
        },
        trigger: { type: "manual" },
      },
    };
    window.sessionStorage.setItem(
      "moonmind.remediation-create-draft.issue-3623",
      JSON.stringify(draft),
    );
    window.history.replaceState(
      {},
      "Create remediation",
      "/workflows/new?intent=remediate&draftId=issue-3623",
    );
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, readyOmnigentCatalog],
      [/^\/api\/v1\/provider-profiles/, () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }]],
      [/^\/api\/omnigent\/agent-profiles$/, readyAgentProfiles],
      [/^\/api\/executions\/mm%3Atarget-3623\?source=temporal$/, { workflowId: "mm:target-3623", runId: "run-target-3623" }],
      [(url, init) => url === "/api/executions" && init?.method === "POST", { workflowId: "mm:remediation-3623" }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(omnigentPayload());

    expect(await screen.findByText("Remediation Draft")).toBeTruthy();
    // An observed manual-mutation release report does not turn the Omnigent
    // diagnosis into a target-repair controller (MoonLadderStudios/MoonMind#5157).
    expect(screen.queryByText("Live remediation observations")).toBeNull();
    expect(screen.queryByText("Manual mutation")).toBeNull();
    expect(screen.queryByRole("option", { name: /Administrator automatic/ })).toBeNull();
    expect(screen.queryByLabelText("Authority")).toBeNull();
    expect(screen.getByRole("status", { name: "Remediation authority" }).textContent).toMatch(
      /Observe-only diagnosis.*cannot retry, cancel, or edit the target/s,
    );
    const start = screen.getByRole("button", { name: "Start Workflow" });
    await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(start);

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith(
      "/workflows/mm%3Aremediation-3623?source=temporal",
    ));
    const createCall = fetchSpy.mock.calls.find(([url, options]) =>
      String(url) === "/api/executions" &&
      (options as RequestInit | undefined)?.method === "POST"
    );
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request).toMatchObject({
      type: "task",
      payload: {
        targetRuntime: "omnigent",
        repository: {
          repository: { name: "MoonLadderStudios/MoonMind" },
          branch: { name: "main" },
        },
        publishMode: "pr",
        omnigent: {
          executionTargetRef: "omnigent-codex-default",
          launchPolicyRef: "on-demand-v1",
        },
        agentProfile: {
          profileId: "team-codex",
          version: 1,
          providerProfileRef: "oauth-1",
          launchPolicyRef: "on-demand-v1",
        },
        task: {
          // The draft predates #5157 and was never submitted, so it is sent as
          // the observe-only diagnosis the form shows, without inert policies.
          remediation: {
            target: draft.remediation.target,
            mode: "snapshot",
            authorityMode: "observe_only",
            evidencePolicy: draft.remediation.evidencePolicy,
            trigger: { type: "manual" },
          },
        },
      },
    });
    expect(Object.keys(request.payload.task.remediation).sort()).toEqual([
      "authorityMode", "evidencePolicy", "mode", "target", "trigger",
    ]);
    // Retired (#4105): the imported draft's retrieval authoring is not
    // resubmitted.
    expect("rag" in request.payload).toBe(false);
    expect("followUpRetrieval" in request.payload).toBe(false);
  });

  it("adopts the active default policy version without requiring a host-policy choice", async () => {
    const activePolicyCatalog = {
      ...readyOmnigentCatalog,
      executionProfiles: [{
        ref: "omnigent-codex-default",
        displayName: "Codex default",
        available: true,
        launchPolicies: [{
          ref: "on-demand-v2",
          displayName: "On-demand Docker",
          hostMode: "on_demand_docker",
          isDefault: true,
        }],
        gateReasons: [],
      }],
    } satisfies components["schemas"]["OmnigentCodexCatalogReadiness"];
    const activePolicyAgentProfiles = [{
      ...readyAgentProfiles[0],
      versions: [{
        version: 1,
        digest: `sha256:${"a".repeat(64)}`,
        document: {
          execution: {
            defaultExecutionProfileRef: "omnigent-codex-default",
            allowedLaunchPolicyRefs: ["on-demand-v2"],
          },
          policyRef: "on-demand-v2",
        },
        validationResult: { ready: true },
      }],
    }];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, activePolicyCatalog],
      [/^\/api\/v1\/provider-profiles/, () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v2" } }]],
      [/^\/api\/omnigent\/agent-profiles$/, activePolicyAgentProfiles],
      [(url, init) => url === "/api/executions" && init?.method === "POST", { workflowId: "mm:omnigent-active-policy" }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });
    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }

    const hostPolicy = await screen.findByLabelText("Host policy");
    await waitFor(() => expect((hostPolicy as HTMLSelectElement).value).toBe("on-demand-v2"));
    expect(within(hostPolicy).getByRole("option", { name: "On-demand Docker (Default)" })).toBeTruthy();
    expect(screen.queryByText(/Choose a compatible Omnigent host policy/)).toBeNull();

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Use the active default policy." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith("/workflows/mm%3Aomnigent-active-policy?source=temporal"));
    const createCall = fetchSpy.mock.calls.find(([url, options]) =>
      String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST",
    );
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload.task.runtime.profileId).toBe("oauth-1");
    expect(request.payload.agentProfile).toBeUndefined();
  });

  it("keeps a host-policy override when Advanced mode is turned off", async () => {
    const twoPolicyCatalog = {
      ...readyOmnigentCatalog,
      executionProfiles: [{
        ref: "omnigent-codex-default",
        displayName: "Codex default",
        available: true,
        launchPolicies: [
          { ref: "on-demand-v1", displayName: "On-demand v1", hostMode: "on_demand_docker", isDefault: true },
          { ref: "pinned-v1", displayName: "Pinned v1", hostMode: "on_demand_docker", isDefault: false },
        ],
        gateReasons: [],
      }],
    } satisfies components["schemas"]["OmnigentCodexCatalogReadiness"];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, twoPolicyCatalog],
      [/^\/api\/v1\/provider-profiles/, () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }]],
      [/^\/api\/omnigent\/agent-profiles$/, readyAgentProfiles],
      [(url, init) => url === "/api/executions" && init?.method === "POST", { workflowId: "mm:omnigent-kept-policy" }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });
    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }

    const hostPolicy = await screen.findByLabelText("Host policy");
    fireEvent.change(hostPolicy, { target: { value: "pinned-v1" } });
    expect((hostPolicy as HTMLSelectElement).value).toBe("pinned-v1");

    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      fireEvent.click(advancedToggle);
    }
    // Closing Advanced hides the control but keeps (and names) the override.
    expect(screen.queryByLabelText("Host policy")).toBeNull();
    expect(screen.queryByLabelText("Execution target")).toBeNull();
    expect(screen.getByText("Overrides: host policy Pinned v1")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Submit with the hidden host override." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith("/workflows/mm%3Aomnigent-kept-policy?source=temporal"));
    const createCall = fetchSpy.mock.calls.find(([url, options]) =>
      String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST",
    );
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload.omnigent).toEqual({ launchPolicyRef: "pinned-v1" });
  });

  it("keeps a historical profile version compatible for an Omnigent rerun", async () => {
    window.history.pushState(
      {},
      "Task Rerun",
      "/workflows/new?rerunExecutionId=mm%3Aomnigent-history",
    );
    const versionedCatalog = {
      ...readyOmnigentCatalog,
      executionProfiles: [{
        ref: "omnigent-codex-default",
        displayName: "Codex default",
        available: true,
        launchPolicies: [
          {
            ref: "on-demand-v2",
            displayName: "On-demand Docker v2",
            hostMode: "on_demand_docker",
            isDefault: true,
          },
          {
            ref: "on-demand-v1",
            displayName: "On-demand Docker v1",
            hostMode: "on_demand_docker",
            isDefault: false,
          },
        ],
        gateReasons: [],
      }],
    } satisfies components["schemas"]["OmnigentCodexCatalogReadiness"];
    const versionedAgentProfiles = [{
      profileId: "team-codex",
      displayName: "Team Codex",
      state: "active",
      activeVersion: 2,
      defaultForRuntime: true,
      versions: [
        {
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          document: {
            execution: {
              defaultExecutionProfileRef: "omnigent-codex-default",
              allowedLaunchPolicyRefs: ["on-demand-v1"],
            },
            policyRef: "on-demand-v1",
          },
          validationResult: { ready: true },
        },
        {
          version: 2,
          digest: `sha256:${"b".repeat(64)}`,
          document: {
            execution: {
              defaultExecutionProfileRef: "omnigent-codex-default",
              allowedLaunchPolicyRefs: ["on-demand-v2"],
            },
            policyRef: "on-demand-v2",
          },
          validationResult: { ready: true },
        },
      ],
    }];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, versionedCatalog],
      [/^\/api\/omnigent\/agent-profiles$/, versionedAgentProfiles],
      [/^\/api\/v1\/provider-profiles/, [{
        profile_id: "oauth-1",
        account_label: "Codex OAuth",
        provider_id: "openai",
      }]],
      [/^\/api\/executions\/mm%3Aomnigent-history\?source=temporal$/, {
        workflowId: "mm:omnigent-history",
        workflowType: "MoonMind.UserWorkflow",
        state: "completed",
        targetRuntime: "omnigent",
        profileId: "oauth-1",
        repository: "MoonLadderStudios/MoonMind",
        branch: "main",
        publishMode: "pr",
        inputParameters: {
          targetRuntime: "omnigent",
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
          profileId: "oauth-1",
          publishMode: "pr",
          reportOutput: { enabled: false },
          agentProfile: { profileId: "team-codex", version: 1 },
          omnigent: {
            executionTargetRef: "omnigent-codex-default",
            launchPolicyRef: "on-demand-v1",
          },
          workflow: {
            instructions: "Rerun the historical Omnigent policy.",
            runtime: { mode: "omnigent", profileId: "oauth-1" },
            publish: { mode: "pr" },
            reportOutput: { enabled: false },
          },
        },
        actions: { canRerun: true },
      }],
      [(url, init) => url === "/api/executions/mm%3Aomnigent-history/update" &&
        init?.method === "POST", {
        accepted: true,
        applied: "continue_as_new",
        execution: { workflowId: "mm:omnigent-history-rerun" },
      }],
      [/^\/api\/github\/branches/, () => defaultBranchOptionsResponse()],
    ], { items: [] }));

    renderWorkflowStartPage(omnigentPayload());

    const hostPolicy = await screen.findByLabelText("Host policy");
    await waitFor(() => {
      expect((hostPolicy as HTMLSelectElement).value).toBe("on-demand-v1");
    });
    expect(screen.queryByText(/Choose a compatible Omnigent host policy/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions/mm%3Aomnigent-history/update",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const updateCall = fetchSpy.mock.calls.find(
      ([url]) => String(url) === "/api/executions/mm%3Aomnigent-history/update",
    );
    expect(JSON.parse(String(updateCall?.[1]?.body))).toMatchObject({
      updateName: "RequestRerun",
      parametersPatch: {
        agentProfile: {
          profileId: "team-codex",
          version: 1,
          providerProfileRef: "oauth-1",
          launchPolicyRef: "on-demand-v1",
        },
        omnigent: {
          executionTargetRef: "omnigent-codex-default",
          launchPolicyRef: "on-demand-v1",
        },
      },
    });
  });

  it("keeps all configured Profiles visible without changing the selected account", async () => {
    const payload = omnigentPayload();
    const initialData = payload.initialData as {
      dashboardConfig: { system: Record<string, unknown> };
    };
    initialData.dashboardConfig.system.omnigentExecutionCatalog = {
      profiles: [
        { ref: "omnigent-codex@1", displayName: "Omnigent Codex", defaultPolicyRef: "codex-on-demand@1", providerRuntime: "codex_cli" },
        { ref: "omnigent-claude@1", displayName: "Omnigent Claude", defaultPolicyRef: "claude-on-demand@1", providerRuntime: "claude_code" },
      ],
      policies: [
        { ref: "codex-on-demand@1", displayName: "Codex on-demand", hostMode: "on_demand_docker" },
        { ref: "claude-on-demand@1", displayName: "Claude on-demand", hostMode: "on_demand_docker" },
      ],
    };
    const catalog = {
      ...readyOmnigentCatalog,
      defaultExecutionProfileRef: "omnigent-codex@1",
      executionProfiles: [
        { ref: "omnigent-codex@1", displayName: "Omnigent Codex", available: true, launchPolicies: [{ ref: "codex-on-demand@1", displayName: "Codex on-demand", hostMode: "on_demand_docker", isDefault: true }], gateReasons: [] },
        { ref: "omnigent-claude@1", displayName: "Omnigent Claude", available: true, launchPolicies: [{ ref: "claude-on-demand@1", displayName: "Claude on-demand", hostMode: "on_demand_docker", isDefault: true }], gateReasons: [] },
      ],
      eligibleProviderProfiles: [
        { profileId: "codex-oauth", label: "OpenAI subscription", providerId: "openai", runtimeId: "codex_cli", busy: false },
        { profileId: "claude-oauth", label: "Anthropic subscription", providerId: "anthropic", runtimeId: "claude_code", busy: false },
      ],
    };
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/omnigent\/codex-catalog-readiness$/, catalog],
      ["runtime_id=claude_code", [{ profile_id: "claude-oauth", account_label: "Anthropic subscription", provider_id: "anthropic" }]],
      [/^\/api\/v1\/provider-profiles/, [{ profile_id: "codex-oauth", is_default: true, account_label: "OpenAI subscription", provider_id: "openai" }, { profile_id: "claude-oauth", account_label: "Anthropic subscription", provider_id: "anthropic" }]],
    ], { items: [] }));

    renderWorkflowStartPage(payload);
    const profileSelect = await screen.findByLabelText("Provider Profile");
    await waitFor(() => expect((profileSelect as HTMLSelectElement).value).toBe("codex-oauth"));
    expect(within(profileSelect).queryByRole("option", { name: /Anthropic subscription/ })).toBeTruthy();
    {
      const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
      if (!advancedToggle.checked) fireEvent.click(advancedToggle);
    }

    expect(screen.queryByLabelText("Execution target")).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    await waitFor(() => expect((profileSelect as HTMLSelectElement).value).toBe("codex-oauth"));
    expect(within(profileSelect).queryByRole("option", { name: /OpenAI subscription/ })).toBeTruthy();
    expect(within(profileSelect).getByRole("option", { name: /Anthropic subscription/ })).toBeTruthy();
  });

  it.each([
    ["deferred", "deferred_minutes", "Minutes from now", "5", { mode: "once" }],
    ["once", "once", "Scheduled For", "2099-01-01T12:00", { mode: "once", scheduledFor: new Date("2099-01-01T12:00").toISOString() }],
    ["recurring", "recurring", "Cron Expression", "0 4 * * *", { mode: "recurring", cron: "0 4 * * *", timezone: "UTC" }],
  ])("submits one Profile identity in %s schedule submissions", async (_label, mode, fieldLabel, fieldValue, expectedSchedule) => {
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        return Promise.resolve({ ok: true, json: async () => readyOmnigentCatalog } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({ ok: true, json: async () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url === "/api/executions" && init?.method === "POST") {
        return Promise.resolve({ ok: true, json: async () => ({ workflowId: `mm:omnigent-${mode}` }) } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: `Exercise ${mode} scheduling.` } });
    fireEvent.change(screen.getByLabelText("Schedule Mode"), { target: { value: mode } });
    fireEvent.change(screen.getByLabelText(fieldLabel), { target: { value: fieldValue } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(fetchSpy.mock.calls.some(([url, options]) => String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST")).toBe(true));
    const createCall = fetchSpy.mock.calls.find(([url, options]) => String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST");
    const request = JSON.parse(String((createCall?.[1] as RequestInit | undefined)?.body));
    expect(request.payload).toMatchObject({
      targetRuntime: "omnigent",
      task: { runtime: { mode: "omnigent", profileId: "oauth-1" } },
      schedule: expectedSchedule,
    });
  });

  it("rejects a selection revoked by no-cache submit-time readiness without substitution", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        const body = readinessRequests === 1
          ? readyOmnigentCatalog
          : { ...readyOmnigentCatalog, available: false, gateReasons: [{ code: "deployment_unready", message: "Omnigent deployment became unavailable." }] };
        return Promise.resolve({ ok: true, json: async () => body } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({ ok: true, json: async () => [{ profile_id: "oauth-1", runtime_id: "codex_cli", account_label: "Codex OAuth", provider_id: "openai", execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" } }] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "oauth-1" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Do not launch stale authority." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(await screen.findByText("Omnigent deployment became unavailable.")).toBeTruthy();
    expect(fetchSpy.mock.calls.some(([url, options]) => String(url) === "/api/executions" && (options as RequestInit | undefined)?.method === "POST")).toBe(false);
    expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("oauth-1");
    const readinessCalls = fetchSpy.mock.calls.filter(
      ([url]) => String(url) === "/api/omnigent/codex-catalog-readiness",
    );
    expect(readinessCalls).toHaveLength(2);
    expect((readinessCalls[1]?.[1] as RequestInit | undefined)?.cache).toBe("no-store");
  });

  it("shows the Start check once while submit-time readiness refreshes", async () => {
    let resolveSubmitReadiness: (response: Response) => void = () => {};
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        if (readinessRequests > 1) {
          return new Promise<Response>((resolve) => {
            resolveSubmitReadiness = resolve;
          });
        }
        return Promise.resolve({
          ok: true,
          json: async () => readyOmnigentCatalog,
        } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              profile_id: "oauth-1",
              account_label: "Codex OAuth",
              provider_id: "openai",
              runtime_id: "codex_cli",
              execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" },
            },
          ],
        } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({
        ok: true,
        json: async () => ({ items: [] }),
      } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), {
      target: { value: "oauth-1" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Show the check once." },
    });
    const start = screen.getByRole("button", { name: "Start Workflow" });
    fireEvent.click(start);

    await waitFor(() => expect(readinessRequests).toBe(2));
    expect(start.classList.contains("queue-submit-primary--arrow-exit")).toBe(true);

    resolveSubmitReadiness({
      ok: false,
      status: 503,
      json: async () => ({ detail: "readiness unavailable" }),
    } as Response);
    expect(
      await screen.findByText("Omnigent readiness could not be verified."),
    ).toBeTruthy();
    expect(start.classList.contains("queue-submit-primary--arrow-exit")).toBe(false);
  });

  it("fails closed when submit-time Omnigent readiness cannot be refreshed", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/omnigent/codex-catalog-readiness") {
        readinessRequests += 1;
        if (readinessRequests > 1) {
          return Promise.resolve({
            ok: false,
            status: 503,
            json: async () => ({ detail: "readiness unavailable" }),
          } as Response);
        }
        return Promise.resolve({
          ok: true,
          json: async () => readyOmnigentCatalog,
        } as Response);
      }
      if (url.startsWith("/api/v1/provider-profiles")) {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              profile_id: "oauth-1",
              account_label: "Codex OAuth",
              provider_id: "openai",
              runtime_id: "codex_cli",
              execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, launchPolicyRef: "on-demand-v1" },
            },
          ],
        } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve(defaultBranchOptionsResponse());
      }
      return Promise.resolve({
        ok: true,
        json: async () => ({ items: [] }),
      } as Response);
    });

    renderWorkflowStartPage(omnigentPayload());
    fireEvent.change(await screen.findByLabelText("Provider Profile"), {
      target: { value: "oauth-1" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Do not launch when readiness cannot be checked." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      await screen.findByText("Omnigent readiness could not be verified."),
    ).toBeTruthy();
    expect(
      fetchSpy.mock.calls.some(
        ([url, options]) =>
          String(url) === "/api/executions" &&
          (options as RequestInit | undefined)?.method === "POST",
      ),
    ).toBe(false);
  });
});

function getStepTypeRadio(step: HTMLElement, label: "Skill" | "Tool" | "Preset") {
  return within(step).getByRole("radio", {
    name: label,
  }) as HTMLInputElement;
}

function selectStepType(step: HTMLElement, label: "Skill" | "Tool" | "Preset") {
  fireEvent.click(getStepTypeRadio(step, label));
}

function withAttachmentPolicy(payload: BootPayload = mockPayload): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...initialData.dashboardConfig.system,
          attachmentPolicy: {
            enabled: true,
            maxCount: 4,
            maxBytes: 1024 * 1024,
            totalBytes: 2 * 1024 * 1024,
            allowedContentTypes: ["image/png", "application/pdf"],
          },
        },
      },
    },
  };
}

function withRuntimeCommandPreview(payload: BootPayload = mockPayload): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  const system = initialData.dashboardConfig.system || {};
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...system,
          supportedAgentRuntimes: [
            "codex_cli",
            "claude_code",
            "opencode",
          ],
          runtimeCommandPreview: {
            hintCatalogVersion: "2026-05-13",
            runtimes: {
              codex_cli: {
                slashCommandPassthrough: true,
                renderMode: "prompt_prefix",
                commandHintsRef: "codex_cli",
              },
              claude_code: {
                slashCommandPassthrough: true,
                renderMode: "prompt_prefix",
                commandHintsRef: "claude_code",
              },
              opencode: {
                slashCommandPassthrough: false,
                renderMode: "plain_prompt",
              },
            },
            knownRuntimeCommandHints: {
              review: {
                label: "Review",
                aliases: ["/review"],
                description:
                  "Ask the selected runtime to review the current task or code state.",
              },
              simplify: {
                label: "Simplify",
                aliases: ["/simplify"],
                description: "Ask the selected runtime to simplify the implementation.",
              },
            },
          },
        },
      },
    },
  };
}

function withDefaultRepository(
  defaultRepository: string,
  payload: BootPayload = mockPayload,
): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...initialData.dashboardConfig.system,
          defaultRepository,
        },
      },
    },
  };
}

function withImageOnlyAttachmentPolicy(
  payload: BootPayload = mockPayload,
): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...initialData.dashboardConfig.system,
          attachmentPolicy: {
            enabled: true,
            maxCount: 4,
            maxBytes: 1024 * 1024,
            totalBytes: 2 * 1024 * 1024,
            allowedContentTypes: ["image/png", "image/jpeg", "image/webp"],
          },
        },
      },
    },
  };
}

/** Synthetic `DataTransfer` for the file drag/drop path onto a step. */
function fileDragEventInit(files: File[]): { dataTransfer: unknown } {
  return {
    dataTransfer: {
      types: ["Files"],
      files,
      items: files.map((file) => ({ kind: "file", getAsFile: () => file })),
      dropEffect: "none",
    },
  };
}

function withDisabledAttachmentPolicy(
  payload: BootPayload = mockPayload,
): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...initialData.dashboardConfig.system,
          attachmentPolicy: {
            enabled: false,
            maxCount: 4,
            maxBytes: 1024 * 1024,
            totalBytes: 2 * 1024 * 1024,
            allowedContentTypes: ["image/png", "image/jpeg", "image/webp"],
          },
        },
      },
    },
  };
}

function withoutDefaultRepository(payload: BootPayload = mockPayload): BootPayload {
  const initialData = payload.initialData as {
    dashboardConfig: {
      system?: Record<string, unknown>;
    };
  };
  return {
    ...payload,
    initialData: {
      ...initialData,
      dashboardConfig: {
        ...initialData.dashboardConfig,
        system: {
          ...initialData.dashboardConfig.system,
          defaultRepository: "",
        },
      },
    },
  };
}

describe("WorkflowStart schedule mode entry", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.localStorage.clear();
    window.history.pushState({}, "Task Create", "/workflows/new");
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: { worker: ["speckit-orchestrate", "pr-resolver"] },
            }),
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [
                {
                  slug: "speckit-demo",
                  title: "Spec Kit Demo",
                  description: "Seed a two-step planning flow.",
                },
              ],
            }),
          } as Response);
        }
        if (url === "/api/presets/speckit-demo") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              slug: "speckit-demo",
              title: "Spec Kit Demo",
              description: "Seed a two-step planning flow.",
              requiredCapabilities: ["jira"],
              inputs: [],
            }),
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [] }),
          } as Response);
        }
      if (url.includes("/api/v1/provider-profiles")) {
          return Promise.resolve({
            ok: true,
            json: async () => [],
          } as Response);
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({}),
        } as Response);
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    window.history.pushState({}, "Task Create", "/workflows/new");
  });

  it("preselects recurring schedule mode from the query parameter", async () => {
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?scheduleMode=recurring",
    );

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const scheduleMode = (await screen.findByLabelText(
      "Schedule Mode",
    )) as HTMLSelectElement;
    expect(scheduleMode.value).toBe("recurring");
    expect(await screen.findByLabelText("Cron Expression")).not.toBeNull();
  });

  it("preselects once schedule mode from the query parameter", async () => {
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?scheduleMode=once",
    );

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const scheduleMode = (await screen.findByLabelText(
      "Schedule Mode",
    )) as HTMLSelectElement;
    expect(scheduleMode.value).toBe("once");
    expect(await screen.findByLabelText("Scheduled For")).not.toBeNull();
  });

  it("keeps immediate schedule mode as the default without the query parameter", async () => {
    window.history.pushState({}, "Task Create", "/workflows/new");

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const scheduleMode = (await screen.findByLabelText(
      "Schedule Mode",
    )) as HTMLSelectElement;
    expect(scheduleMode.value).toBe("immediate");
  });

});

describe("Task Create MM-641 authoring validation", () => {
  let fetchSpy: MockInstance;

  function latestCreateRequest(): Record<string, unknown> {
    const executionCall = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    expect(executionCall).toBeTruthy();
    return JSON.parse(String(executionCall?.[1]?.body || "{}")) as Record<
      string,
      unknown
    >;
  }

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL, _init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: { worker: ["moonspec-orchestrate", "pr-resolver"] },
            }),
          } as Response);
        }
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [
                { value: "main", label: "main", source: "github" },
                {
                  value: "feature/mm-641-create-page",
                  label: "feature/mm-641-create-page",
                  source: "github",
                },
              ],
              defaultBranch: "main",
              error: null,
            }),
          } as Response);
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve({
            ok: true,
            json: async () => [
              {
                profile_id: "profile:codex-default",
                account_label: "Codex Default",
                is_default: true,
              },
            ],
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [] }),
          } as Response);
        }
        if (
          url.startsWith(
            "/api/executions?source=temporal&pageSize=50&workflowType=MoonMind.UserWorkflow&entry=user_workflow",
          )
        ) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [
                {
                  taskId: "mm:dep-641",
                  workflowType: "MoonMind.UserWorkflow",
                  entry: "user_workflow",
                  title: "Prepare MM-641 source brief",
                  state: "completed",
                },
              ],
            }),
          } as Response);
        }
        // Rerun source whose run already authored context retrieval, used to
        // prove the Advanced mode disclosure never hides an inherited policy.
        if (url === "/api/executions/mm%3Aretrieval-rerun?source=temporal") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              workflowId: "mm:retrieval-rerun",
              workflowType: "MoonMind.UserWorkflow",
              state: "completed",
              targetRuntime: "codex_cli",
              repository: "MoonLadderStudios/MoonMind",
              startingBranch: "main",
              publishMode: "pr",
              inputParameters: {
                targetRuntime: "codex_cli",
                rag: { collections: ["docs"], required: true },
                followUpRetrieval: { enabled: true, collections: ["docs"] },
                workflow: {
                  instructions: "Rerun a run that authored context retrieval.",
                  runtime: { mode: "codex_cli" },
                  git: { startingBranch: "main" },
                  publish: { mode: "pr" },
                },
              },
              actions: { canRerun: true },
            }),
          } as Response);
        }
        if (url === "/api/executions/mm%3Aretrieval-rerun/update") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              accepted: true,
              applied: "continue_as_new",
              message: "Rerun requested. New execution created.",
              execution: { workflowId: "mm:retrieval-rerun-created" },
              continueAsNewCause: "manual_rerun",
            }),
          } as Response);
        }
        if (url === "/api/executions") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              workflowId: "mm:workflow-641",
              runId: "run-641",
              state: "queued",
            }),
          } as Response);
        }
        if (url === "/api/artifacts") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              artifact_ref: {
                artifact_id: "art-mm641",
              },
              upload: {
                mode: "single",
                upload_url: "/api/artifacts/art-mm641/content",
                expires_at: "2026-05-12T00:00:00Z",
                max_size_bytes: 100000,
                required_headers: {},
              },
            }),
          } as Response);
        }
        if (url === "/api/artifacts/art-mm641/content") {
          return Promise.resolve({
            ok: true,
            text: async () => "",
          } as Response);
        }
        if (url === "/api/artifacts/art-mm641/complete") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ artifactId: "art-mm641", status: "complete" }),
          } as Response);
        }
        return Promise.reject(new Error(`Unhandled fetch ${url}`));
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("does not offer Jira issue browsing even when a stale runtime config advertises it", async () => {
    const initialData = mockPayload.initialData as {
      dashboardConfig: {
        sources?: Record<string, unknown>;
        system?: Record<string, unknown>;
      };
    };
    const staleJiraBrowserPayload: BootPayload = {
      ...mockPayload,
      initialData: {
        ...initialData,
        dashboardConfig: {
          ...initialData.dashboardConfig,
          sources: {
            ...initialData.dashboardConfig.sources,
            jira: {
              connections: "/api/jira/connections/verify",
              projects: "/api/jira/projects",
              boards: "/api/jira/projects/{projectKey}/boards",
              columns: "/api/jira/boards/{boardId}/columns",
              issues: "/api/jira/boards/{boardId}/issues",
              issue: "/api/jira/issues/{issueKey}",
            },
          },
          system: {
            ...initialData.dashboardConfig.system,
            jiraIntegration: { enabled: true },
          },
        },
      },
    };

    renderWithClient(<WorkflowStartPage payload={staleJiraBrowserPayload} />);

    expect(await screen.findByLabelText("Instructions")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Browse Jira/ })).toBeNull();
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url).startsWith("/api/jira/")),
    ).toBe(false);
  });

  function expectBranchlessRepositorySubmission(): void {
    const payload = latestCreateRequest().payload as Record<string, unknown>;
    // A bare repository name is the shared branchless form (the CLI sends the
    // same): the backend clones the remote's default branch.
    expect(payload.repository).toBe("MoonLadderStudios/MoonMind");
  }

  it("submits a repository source with an omitted branch when no default branch is discovered", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/github/branches")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [], defaultBranch: null, error: null }),
        } as Response);
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branchInput = await screen.findByLabelText("Branch");
    await waitFor(() => {
      expect(branchInput.getAttribute("placeholder")).not.toBe("Loading branches...");
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Use the repository default branch." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expectBranchlessRepositorySubmission();
  });

  it("submits a repository source without waiting for default-branch discovery", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/github/branches")) {
        return new Promise<Response>(() => {});
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branchInput = await screen.findByLabelText("Branch");
    await waitFor(() => {
      expect(branchInput.getAttribute("placeholder")).toBe("Loading branches...");
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Start before branch discovery settles." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expectBranchlessRepositorySubmission();
  });

  it("submits an authored-then-cleared branch as omitted, never the prior value", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branchInput = await screen.findByLabelText("Branch");
    await waitFor(() => {
      expect(branchInput.getAttribute("placeholder")).not.toBe("Loading branches...");
    });
    fireEvent.change(branchInput, { target: { value: "feature/mm-641" } });
    fireEvent.change(branchInput, { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Clear the authored branch." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expectBranchlessRepositorySubmission();
  });

  it("keeps authored branch text and a newly selected repository when a lookup resolves late", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    const pendingLookups: Array<() => void> = [];
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/github/branches")) {
        return new Promise<Response>((resolve) => {
          pendingLookups.push(() =>
            resolve({
              ok: true,
              json: async () => ({
                items: [{ value: "late-default", label: "late-default" }],
                defaultBranch: "late-default",
                error: null,
              }),
            } as Response),
          );
        });
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branchInput = (await screen.findByLabelText("Branch")) as HTMLInputElement;
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "octo/other-repo" },
    });
    fireEvent.change(branchInput, { target: { value: "feature/authored" } });
    await act(async () => {
      pendingLookups.splice(0).forEach((resolveLookup) => resolveLookup());
    });

    expect(branchInput.value).toBe("feature/authored");
    expect((screen.getByLabelText("Repository") as HTMLInputElement).value).toBe(
      "octo/other-repo",
    );
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Keep authored source." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.repository).toEqual({
      provider: "git",
      repository: { name: "octo/other-repo" },
      branch: { name: "feature/authored" },
    });
  });

  it("renders repository branch and publish mode inside the floating Submit bar", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const stepsSection = await waitFor(() => {
      const section = document.querySelector<HTMLElement>(
        '[data-canonical-create-section="Steps"]',
      );
      expect(section).not.toBeNull();
      return section as HTMLElement;
    });
    const submitSection = document.querySelector<HTMLElement>(
      '[data-canonical-create-section="Submit"]',
    );
    const createButton = screen.getByRole("button", { name: "Start Workflow" });
    const repoInput = await screen.findByLabelText("Repository");
    const branchInput = screen.getByLabelText("Branch");
    const publishModeSelect = screen.getByLabelText("Publish Mode");
    const floatingBar = createButton.closest(".queue-floating-bar");
    const floatingBarRow = createButton.closest(".queue-floating-bar-row");

    expect(floatingBar).not.toBeNull();
    expect(floatingBarRow).not.toBeNull();
    expect(repoInput.closest(".queue-floating-bar")).toBe(floatingBar);
    expect(branchInput.closest(".queue-floating-bar")).toBe(floatingBar);
    expect(publishModeSelect.closest(".queue-floating-bar")).toBe(floatingBar);
    expect(repoInput.closest(".queue-floating-bar-row")).toBe(floatingBarRow);
    expect(branchInput.closest(".queue-floating-bar-row")).toBe(floatingBarRow);
    expect(publishModeSelect.closest(".queue-floating-bar-row")).toBe(
      floatingBarRow,
    );
    expect(createButton.closest(".queue-floating-bar")).toBe(floatingBar);
    expect(createButton.closest(".queue-floating-bar-row")).toBe(floatingBarRow);
    expect(repoInput.closest('[data-canonical-create-section="Submit"]')).toBe(
      submitSection,
    );
    expect(branchInput.closest('[data-canonical-create-section="Submit"]')).toBe(
      submitSection,
    );
    expect(
      publishModeSelect.closest('[data-canonical-create-section="Submit"]'),
    ).toBe(submitSection);
    expect(repoInput.closest('[data-canonical-create-section="Steps"]')).toBeNull();
    expect(branchInput.closest('[data-canonical-create-section="Steps"]')).toBeNull();
    expect(
      publishModeSelect.closest('[data-canonical-create-section="Steps"]'),
    ).toBeNull();
    expect(createButton.closest('[data-canonical-create-section="Submit"]')).toBe(
      submitSection,
    );
    expect(stepsSection).not.toBeNull();
  });

  it("hides Priority and Max Attempts behind the Advanced mode toggle", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    await screen.findByLabelText("Instructions");
    const executionControls = document.querySelector<HTMLElement>(
      '[data-canonical-create-section="Execution controls"]',
    );
    expect(executionControls).not.toBeNull();
    const controls = executionControls as HTMLElement;

    expect(within(controls).queryByLabelText("Priority")).toBeNull();
    expect(within(controls).queryByLabelText("Max Attempts")).toBeNull();

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(controls).getByLabelText("Priority")).toBeTruthy();
    expect(within(controls).getByLabelText("Max Attempts")).toBeTruthy();

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(controls).queryByLabelText("Priority")).toBeNull();
    expect(within(controls).queryByLabelText("Max Attempts")).toBeNull();
  });

  it("remembers the guided vs expert (Advanced mode) default across reload (MM-964)", async () => {
    const view = renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
    await screen.findByLabelText("Instructions");

    const advancedToggle = screen.getByLabelText("Advanced mode") as HTMLInputElement;
    // Default is guided mode (Advanced off) with no stored preference.
    expect(advancedToggle.checked).toBe(false);

    fireEvent.click(advancedToggle);
    expect(
      (screen.getByLabelText("Advanced mode") as HTMLInputElement)
        .checked,
    ).toBe(true);
    expect(window.localStorage.getItem("moonmind.dashboard.preferences")).toContain(
      '"createExpertMode":true',
    );

    // Simulate a reload: a fresh mount reads the persisted expert default.
    view.unmount();
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
    await screen.findByLabelText("Instructions");
    expect(
      (screen.getByLabelText("Advanced mode") as HTMLInputElement)
        .checked,
    ).toBe(true);
  });

  it("submits Priority and Max Attempts values kept while Advanced mode is off", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const primaryStep = (await screen.findByText("Step 1")).closest("section");
    expect(primaryStep).not.toBeNull();

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Run end-to-end regression flow." },
    });
    fireEvent.change(screen.getByLabelText(/^Repository$/), {
      target: { value: "MoonLadderStudios/MoonMind" },
    });
    fireEvent.change(
      within(primaryStep as HTMLElement).getByRole("combobox", { name: /skill/i }),
      { target: { value: "speckit-orchestrate" } },
    );

    const controls = document.querySelector<HTMLElement>(
      '[data-canonical-create-section="Execution controls"]',
    ) as HTMLElement;
    expect(controls).not.toBeNull();

    // Reveal the advanced controls, set non-default values, then hide the
    // controls again before submitting.
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(within(controls).getByLabelText("Priority"), {
      target: { value: "7" },
    });
    fireEvent.change(within(controls).getByLabelText("Max Attempts"), {
      target: { value: "5" },
    });
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(controls).queryByLabelText("Priority")).toBeNull();
    expect(within(controls).queryByLabelText("Max Attempts")).toBeNull();
    expect(screen.getByText("Overrides: priority 7, max attempts 5")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    // Hiding the controls never drops the values they hold.
    const request = latestCreateRequest();
    expect(request.priority).toBe(7);
    expect(request.maxAttempts).toBe(5);
  });

  describe("option disclosures (#4872)", () => {
    function disclosure(id: string): HTMLDetailsElement {
      const element = document.querySelector<HTMLDetailsElement>(
        `details[data-create-disclosure="${id}"]`,
      );
      expect(element).not.toBeNull();
      return element as HTMLDetailsElement;
    }

    function disclosureSummary(id: string): string {
      return (
        disclosure(id).querySelector("[data-create-disclosure-summary]")?.textContent || ""
      );
    }

    function setDisclosure(id: string, open: boolean) {
      const element = disclosure(id);
      if (element.open !== open) {
        fireEvent.click(element.querySelector("summary") as HTMLElement);
        element.open = open;
      }
    }

    async function fillOptionValues() {
      fireEvent.change(await screen.findByLabelText("Instructions"), {
        target: { value: "Run the dependent stage." },
      });
      fireEvent.change(screen.getByLabelText("Schedule Mode"), {
        target: { value: "recurring" },
      });
      fireEvent.change(screen.getByLabelText("Cron Expression"), {
        target: { value: "0 9 * * 1" },
      });
      fireEvent.change(screen.getByLabelText("Timezone"), {
        target: { value: "Europe/Paris" },
      });
      fireEvent.change(screen.getByLabelText("Schedule Name"), {
        target: { value: "Weekly brief" },
      });
      await waitFor(() => {
        const select = screen.getByRole("combobox", { name: "Prerequisite" }) as HTMLSelectElement;
        expect(Array.from(select.options).map((option) => option.value)).toContain("mm:dep-641");
      });
      fireEvent.change(screen.getByRole("combobox", { name: "Prerequisite" }), {
        target: { value: "mm:dep-641" },
      });
      fireEvent.click(screen.getByLabelText("Produce report artifact"));
      fireEvent.click(screen.getByLabelText("Advanced mode"));
      fireEvent.change(screen.getByLabelText("Priority"), { target: { value: "7" } });
      fireEvent.change(screen.getByLabelText("Max Attempts"), { target: { value: "5" } });
    }

    async function submitAndCapture(): Promise<Record<string, unknown>> {
      fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
      await waitFor(() => {
        expect(fetchSpy).toHaveBeenCalledWith(
          "/api/executions",
          expect.objectContaining({ method: "POST" }),
        );
      });
      return latestCreateRequest();
    }

    it("collapses Schedule, Dependencies and Report behind one-line summaries", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await screen.findByLabelText("Instructions");

      expect(disclosure("schedule").open).toBe(false);
      expect(disclosureSummary("schedule")).toBe("Runs now");
      expect(disclosure("dependencies").open).toBe(false);
      expect(disclosureSummary("dependencies")).toBe("No prerequisites");
      expect(disclosure("report").open).toBe(false);
      expect(disclosureSummary("report")).toBe("Report: off");
    });

    it("summarizes the values a collapsed disclosure holds", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await fillOptionValues();

      expect(disclosureSummary("schedule")).toBe("Recurring: 0 9 * * 1 (Europe/Paris)");
      expect(disclosureSummary("dependencies")).toBe("Waits for Prepare MM-641 source brief");
      expect(disclosureSummary("report")).toBe("Report: on");
    });

    it("lists prerequisites by title with the workflow ID kept secondary", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await screen.findByLabelText("Instructions");

      const select = screen.getByRole("combobox", { name: "Prerequisite" }) as HTMLSelectElement;
      await waitFor(() => {
        expect(Array.from(select.options).map((option) => option.value)).toContain("mm:dep-641");
      });
      const option = Array.from(select.options).find((item) => item.value === "mm:dep-641");
      expect(option?.textContent).toBe("Prepare MM-641 source brief");
      expect(option?.title).toBe("mm:dep-641");
    });

    it("places the Advanced mode toggle after the form controls", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await screen.findByLabelText("Instructions");

      const toggle = screen.getByLabelText("Advanced mode");
      const steps = document.querySelector('[data-canonical-create-section="Steps"]');
      const controls = document.querySelector(
        '[data-canonical-create-section="Execution controls"]',
      );
      expect(
        toggle.compareDocumentPosition(steps as Node) & Node.DOCUMENT_POSITION_PRECEDING,
      ).toBeTruthy();
      expect(
        toggle.compareDocumentPosition(controls as Node) & Node.DOCUMENT_POSITION_PRECEDING,
      ).toBeTruthy();
    });

    it("names each override a closed Advanced mode keeps", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await screen.findByLabelText("Instructions");

      fireEvent.click(screen.getByLabelText("Advanced mode"));
      fireEvent.change(screen.getByLabelText("Priority"), { target: { value: "-2" } });
      fireEvent.change(screen.getByLabelText("Max Attempts"), { target: { value: "5" } });
      expect(screen.queryByText(/^Overrides:/)).toBeNull();
      fireEvent.click(screen.getByLabelText("Advanced mode"));

      expect(screen.getByText("Overrides: priority -2, max attempts 5")).toBeTruthy();
    });

    it("submits the same values whether the disclosures are open or closed", async () => {
      const openView = renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await fillOptionValues();
      for (const id of ["schedule", "dependencies", "report"]) {
        setDisclosure(id, true);
      }
      const openRequest = await submitAndCapture();
      openView.unmount();
      fetchSpy.mockClear();
      window.localStorage.clear();
      // This is a separate authoring journey, not a reload/retry of the first.
      window.history.pushState({}, "", "/workflows/new");

      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await fillOptionValues();
      for (const id of ["schedule", "dependencies", "report"]) {
        setDisclosure(id, false);
      }
      fireEvent.click(screen.getByLabelText("Advanced mode"));
      expect(screen.queryByLabelText("Priority")).toBeNull();
      const closedRequest = await submitAndCapture();

      const openTask = (openRequest.payload as { task: Record<string, unknown> }).task;
      const closedTask = (closedRequest.payload as { task: Record<string, unknown> }).task;
      expect(closedTask.idempotencyKey).not.toBe(openTask.idempotencyKey);
      // Disclosure state changes no authored execution values; only the new
      // draft's admission identity differs.
      closedTask.idempotencyKey = openTask.idempotencyKey;
      expect(closedRequest).toEqual(openRequest);
      expect(closedRequest.priority).toBe(7);
      expect(closedRequest.maxAttempts).toBe(5);
      expect(JSON.stringify(closedRequest)).toContain("0 9 * * 1");
      expect(JSON.stringify(closedRequest)).toContain("mm:dep-641");
    }, 20000);

    it("opens a collapsed Schedule disclosure to show its validation error", async () => {
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      fireEvent.change(await screen.findByLabelText("Instructions"), {
        target: { value: "Schedule without cron." },
      });
      fireEvent.change(screen.getByLabelText("Schedule Mode"), {
        target: { value: "recurring" },
      });
      setDisclosure("schedule", false);

      fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

      expect(
        await screen.findByText("Cron expression is required for recurring scheduling."),
      ).toBeTruthy();
      await waitFor(() => expect(disclosure("schedule").open).toBe(true));
      expect(document.activeElement).toBe(screen.getByLabelText("Cron Expression"));
    });

    it("renders the page title as the single h1 and sets the tab title", async () => {
      document.title = "";
      renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      await screen.findByLabelText("Instructions");

      expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
      expect(document.title).toBe("Start Workflow | MoonMind");
    });
  });

  it("offers no retired retrieval authoring in Advanced mode and submits no vector fields", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Run without native retrieval." },
    });
    fireEvent.change(screen.getByLabelText(/^Repository$/), {
      target: { value: "MoonLadderStudios/MoonMind" },
    });

    const controls = document.querySelector<HTMLElement>(
      '[data-canonical-create-section="Execution controls"]',
    ) as HTMLElement;
    expect(controls).not.toBeNull();

    // Native retrieval is retired (#4103): Advanced mode no longer presents a
    // retrieval disclosure or advertises it as an advanced capability.
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(controls).queryByText(/context retrieval/i)).toBeNull();
    expect(within(controls).queryByText(/\bRAG\b/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect("rag" in payload).toBe(false);
    expect("followUpRetrieval" in payload).toBe(false);
  });

  it("strips the inherited retired rerun retrieval policy", async () => {
    window.history.pushState(
      {},
      "Task Rerun",
      "/workflows/new?rerunExecutionId=mm%3Aretrieval-rerun",
    );

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const instructions = (await screen.findByLabelText(
      "Instructions",
    )) as HTMLTextAreaElement;
    await waitFor(() => {
      expect(instructions.value).toBe(
        "Rerun a run that authored context retrieval.",
      );
    });

    fireEvent.change(instructions, {
      target: { value: "Rerun with the inherited retrieval policy." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions/mm%3Aretrieval-rerun/update",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const updateCall = fetchSpy.mock.calls
      .filter(
        ([url]) =>
          String(url) === "/api/executions/mm%3Aretrieval-rerun/update",
      )
      .at(-1);
    const request = JSON.parse(String(updateCall?.[1]?.body)) as {
      parametersPatch: Record<string, unknown>;
    };
    // Retired (#4105): the inherited rerun retrieval policy is stripped, never
    // resubmitted.
    expect("rag" in request.parametersPatch).toBe(false);
    expect("followUpRetrieval" in request.parametersPatch).toBe(false);
  });

  // MoonLadderStudios/MoonMind#2619: edit and rerun keep recorded intent.
  function mockRecordedExecution(
    execution: Record<string, unknown>,
    updateResponse: () => Response = () =>
      ({
        ok: true,
        json: async () => ({
          accepted: true,
          applied: "continue_as_new",
          message: "Rerun requested.",
          execution: { workflowId: "mm:recorded-next" },
        }),
      }) as Response,
  ): Array<Record<string, unknown>> {
    const workflowId = encodeURIComponent(String(execution.workflowId));
    const updates: Array<Record<string, unknown>> = [];
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === `/api/executions/${workflowId}?source=temporal`) {
        return Promise.resolve({ ok: true, json: async () => execution } as Response);
      }
      if (url === `/api/executions/${workflowId}/update`) {
        updates.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>);
        return Promise.resolve(updateResponse());
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });
    return updates;
  }

  const recordedGitLabTarget = {
    provider: "git",
    connectionRef: "repository-connection:team-gitlab",
    repository: { name: "gitlab.example.com/platform/deployer" },
    branch: { name: "develop" },
  };

  it("reruns an object-form repository and keeps its connection on a branch-only change", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:object-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "branch",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: recordedGitLabTarget,
        publishMode: "branch",
        workflow: {
          instructions: "Deploy the release.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "branch" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Aobject-rerun");
    // An accepted rerun locks its form, so each request starts from a fresh page.
    const openRerun = async () => {
      const view = renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      const repository = (await screen.findByLabelText("Repository")) as HTMLInputElement;
      await waitFor(() => expect(repository.value).toBe("gitlab.example.com/platform/deployer"));
      const branch = screen.getByLabelText("Branch") as HTMLInputElement;
      await waitFor(() => expect(branch.value).toBe("develop"));
      return { view, branch };
    };

    const unchangedRerun = await openRerun();
    expect((screen.getByLabelText("Publish Mode") as HTMLSelectElement).value).toBe("branch");

    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    // An unchanged rerun resubmits the recorded target as-is (or not at all).
    const unchanged = updates[0]?.parametersPatch as Record<string, unknown> | null;
    expect(unchanged?.repository ?? recordedGitLabTarget).toEqual(recordedGitLabTarget);
    unchangedRerun.view.unmount();

    const { branch } = await openRerun();
    fireEvent.change(branch, { target: { value: "release" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(2));
    const patch = updates[1]?.parametersPatch as Record<string, unknown>;
    expect(patch.repository).toEqual({
      ...recordedGitLabTarget,
      branch: { name: "release" },
    });
    expect(patch.publishMode).toBe("branch");
    expect(patch.workspace).toBeNull();
  });

  it("drops the recorded branch when a rerun changes the repository", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:object-move",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: recordedGitLabTarget,
        publishMode: "none",
        workflow: {
          instructions: "Deploy the release.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Aobject-move");
    // An accepted rerun locks its form, so each request starts from a fresh page.
    const openMovedRerun = async () => {
      const view = renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
      const repository = (await screen.findByLabelText("Repository")) as HTMLInputElement;
      await waitFor(() => expect(repository.value).toBe("gitlab.example.com/platform/deployer"));
      const branch = screen.getByLabelText("Branch") as HTMLInputElement;
      await waitFor(() => expect(branch.value).toBe("develop"));
      fireEvent.change(repository, { target: { value: "gitlab.example.com/platform/tools" } });
      await waitFor(() => expect(branch.value).toBe(""));
      return { view, branch };
    };

    const movedRerun = await openMovedRerun();
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    expect((updates[0]?.parametersPatch as Record<string, unknown>).repository).toBe(
      "gitlab.example.com/platform/tools",
    );
    movedRerun.view.unmount();

    // A branch authored for the new repository is kept.
    const { branch } = await openMovedRerun();
    fireEvent.change(branch, { target: { value: "release" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(2));
    expect((updates[1]?.parametersPatch as Record<string, unknown>).repository).toEqual({
      provider: "git",
      repository: { name: "gitlab.example.com/platform/tools" },
      branch: { name: "release" },
    });
  });

  it("reruns as scratch when the recorded repository is cleared", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:object-clear",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: recordedGitLabTarget,
        branch: "develop",
        publishMode: "none",
        workflow: {
          instructions: "Deploy the release.",
          runtime: { mode: "codex_cli" },
          git: { branch: "develop" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Aobject-clear");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repository = (await screen.findByLabelText("Repository")) as HTMLInputElement;
    await waitFor(() => expect(repository.value).toBe("gitlab.example.com/platform/deployer"));
    fireEvent.change(repository, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));

    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    // The server merges the patch over the recorded parameters, so the cleared
    // source must be stated as null rather than omitted.
    expect(patch.repository).toBeNull();
    expect(patch.branch).toBeNull();
    expect(patch.workspace).toBeNull();
    expect(patch.workflow).not.toHaveProperty("git");
  });

  it("keeps a recorded publish mode when the Skill's default loads later", async () => {
    mockPublishContractCatalogs();
    mockRecordedExecution({
      workflowId: "mm:recorded-publish",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "MoonLadderStudios/MoonMind",
        publishMode: "none",
        workflow: {
          instructions: "Run the self-publishing skill without publishing.",
          runtime: { mode: "codex_cli" },
          tool: { type: "skill", name: "custom-self-publisher" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Arecorded-publish");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const publish = (await screen.findByLabelText("Publish Mode")) as HTMLSelectElement;
    await waitFor(() =>
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url).startsWith("/api/workflows/skills")),
      ).toBe(true),
    );
    await waitFor(() =>
      expect((screen.getByLabelText("Repository") as HTMLInputElement).value).toBe(
        "MoonLadderStudios/MoonMind",
      ),
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(publish.value).toBe("none");
  });

  it("asks a comparison run to change the Harness, Provider Profile, or model", async () => {
    mockRecordedExecution({
      workflowId: "mm:compare-copy",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "MoonLadderStudios/MoonMind",
        workflow: {
          instructions: "Compare this run.",
          runtime: { mode: "codex_cli" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState(
      {},
      "Task Comparison",
      "/workflows/new?rerunExecutionId=mm%3Acompare-copy&mode=compare",
    );

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    expect(
      await screen.findByText(
        "You are starting a comparison run. Choose a different Harness, Provider Profile, or model to compare results with the source run.",
      ),
    ).toBeTruthy();
  });

  it("round-trips an anonymous public-repository read through rerun", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:anonymous-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "octo/public",
        publishMode: "none",
        workspaceSpec: {
          workspaceSource: { kind: "repository", repository: "octo/public", accessMode: "anonymous" },
        },
        workflow: {
          instructions: "Summarize the public repository.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Aanonymous-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const anonymous = (await screen.findByLabelText(
      "Read without credentials (public repository)",
    )) as HTMLInputElement;
    expect(anonymous.checked).toBe(true);
    expect(screen.getByLabelText("Publish Mode").getAttribute("title")).toBe(
      "Reads octo/public without credentials and saves results on this workflow; nothing is published.",
    );

    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    expect(patch.repository).toBe("octo/public");
    expect(patch.publishMode).toBe("none");
    expect(patch.workspace).toEqual({
      workspaceSource: {
        kind: "repository",
        repository: "octo/public",
        branch: "docs",
        accessMode: "anonymous",
      },
    });
  });

  it("keeps the recorded connection when the Branch is cleared", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:branchless-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: recordedGitLabTarget,
        publishMode: "none",
        workflow: {
          instructions: "Deploy the release.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Abranchless-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branch = (await screen.findByLabelText("Branch")) as HTMLInputElement;
    await waitFor(() => expect(branch.value).toBe("develop"));
    fireEvent.change(branch, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    // A target object needs a branch, so the connection travels in the source.
    expect(patch.repository).toBe("gitlab.example.com/platform/deployer");
    expect(patch.workspace).toEqual({
      workspaceSource: {
        kind: "repository",
        repository: "gitlab.example.com/platform/deployer",
        connectionRef: "repository-connection:team-gitlab",
      },
    });
  });

  it("keeps a non-Git provider in the source when the Branch is cleared", async () => {
    const recordedLoreTarget = {
      provider: "lore",
      connectionRef: "repository-connection:lore-studio",
      repository: { name: "studio/game" },
      branch: { name: "main" },
    };
    const updates = mockRecordedExecution({
      workflowId: "mm:lore-branchless-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: recordedLoreTarget,
        publishMode: "none",
        workflow: {
          instructions: "Build the level.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Alore-branchless-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branch = (await screen.findByLabelText("Branch")) as HTMLInputElement;
    await waitFor(() => expect(branch.value).toBe("main"));
    fireEvent.change(branch, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    expect(patch.workspace).toEqual({
      provider: "lore",
      workspaceSource: {
        kind: "repository",
        repository: "studio/game",
        connectionRef: "repository-connection:lore-studio",
      },
    });
  });

  it("drops recorded repository aliases when rebuilding the workspace source", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:aliased-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "octo/app",
        publishMode: "none",
        workspaceSpec: {
          repository: "octo/app",
          branch: "main",
          repositoryTarget: {
            provider: "git",
            connectionRef: "repository-connection:team-gitlab",
            repository: { name: "octo/app" },
            branch: { name: "main" },
          },
          workspaceSource: {
            kind: "repository",
            repository: "octo/app",
            branch: "main",
            accessMode: "explicit",
          },
        },
        workflow: {
          instructions: "Review the app.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Aaliased-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repository = (await screen.findByLabelText("Repository")) as HTMLInputElement;
    await waitFor(() => expect(repository.value).toBe("octo/app"));
    fireEvent.change(repository, { target: { value: "octo/other" } });
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "dev" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    // Checkout reads the top-level target first, so the old one cannot stay.
    expect(patch.workspace).toEqual({
      workspaceSource: {
        kind: "repository",
        repository: "octo/other",
        branch: "dev",
        accessMode: "explicit",
        connectionRef: "repository-connection:team-gitlab",
      },
    });
  });

  it("rebuilds a recorded repository workspace from the edited repository and branch", async () => {
    const updates = mockRecordedExecution({
      workflowId: "mm:routed-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "octo/app",
        publishMode: "none",
        workspaceSpec: {
          workspaceSource: {
            kind: "repository",
            repository: "octo/app",
            branch: "main",
            accessMode: "routed",
          },
        },
        workflow: {
          instructions: "Review the app.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Arouted-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repository = (await screen.findByLabelText("Repository")) as HTMLInputElement;
    await waitFor(() => expect(repository.value).toBe("octo/app"));
    fireEvent.change(repository, { target: { value: "octo/other" } });
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "dev" } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    expect(patch.repository).toBe("octo/other");
    expect(patch.workspace).toEqual({
      workspaceSource: {
        kind: "repository",
        repository: "octo/other",
        branch: "dev",
        accessMode: "routed",
      },
    });
  });

  it("explains and resubmits a recorded checkpoint source unchanged on rerun", async () => {
    const recordedWorkspace = {
      workspaceSource: {
        kind: "checkpoint",
        checkpointRef: "art_01CHECKPOINTSOURCE",
        baseRepository: { name: "octo/app", branch: "main" },
      },
    };
    const updates = mockRecordedExecution({
      workflowId: "mm:checkpoint-rerun",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "octo/app",
        publishMode: "none",
        workspaceSpec: recordedWorkspace,
        workflow: {
          instructions: "Continue the saved work.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
        },
      },
      actions: { canRerun: true },
    });
    window.history.pushState({}, "Task Rerun", "/workflows/new?rerunExecutionId=mm%3Acheckpoint-rerun");

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    expect(
      await screen.findByText(
        "This run starts from its recorded checkpoint source, which is kept unchanged. To start from other saved work, use Continue on the saved result in the workflow's details.",
      ),
    ).toBeTruthy();
    const instructions = (await screen.findByLabelText("Instructions")) as HTMLTextAreaElement;
    await waitFor(() => expect(instructions.value).toBe("Continue the saved work."));
    // A saved-work source is never replaced by a fresh anonymous read.
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(
      screen.queryByLabelText("Read without credentials (public repository)"),
    ).toBeNull();

    fireEvent.change(instructions, { target: { value: "Finish the saved work." } });
    fireEvent.click(screen.getByRole("button", { name: "Start New Run" }));
    await waitFor(() => expect(updates).toHaveLength(1));
    const patch = updates[0]?.parametersPatch as Record<string, unknown>;
    expect(patch.workspace).toEqual(recordedWorkspace);
    expect(patch.repository).toBe("octo/app");
    expect(patch.publishMode).toBe("none");
  });

  it("defaults an anonymous read to None even when the Skill publishes itself", async () => {
    mockPublishContractCatalogs();
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const primaryStep = (await screen.findByText("Step 1")).closest("section");
    const skillSelect = within(primaryStep as HTMLElement).getByRole("combobox", {
      name: /skill/i,
    });
    const publish = screen.getByLabelText("Publish Mode") as HTMLSelectElement;
    fireEvent.change(skillSelect, { target: { value: "custom-self-publisher" } });
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "octo/public" },
    });
    await waitFor(() => expect(publish.value).toBe("auto"));

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.click(screen.getByLabelText("Read without credentials (public repository)"));
    await waitFor(() => expect(publish.value).toBe("none"));
  });

  it("offers an anonymous public-repository read as an advanced source choice", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Summarize the public repository." },
    });
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "octo/public" },
    });
    const anonymousLabel = "Read without credentials (public repository)";
    // Ordinary work keeps the default connection and shows no extra choice.
    expect(screen.queryByLabelText(anonymousLabel)).toBeNull();

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.click(screen.getByLabelText(anonymousLabel));
    const publish = screen.getByLabelText("Publish Mode") as HTMLSelectElement;
    await waitFor(() => expect(publish.value).toBe("none"));
    expect(within(publish).getByRole("option", { name: "PR" })).toHaveProperty("disabled", true);
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.repository).toBe("octo/public");
    expect(payload.publishMode).toBe("none");
    expect(payload.workspace).toEqual({
      workspaceSource: {
        kind: "repository",
        repository: "octo/public",
        branch: "docs",
        accessMode: "anonymous",
      },
    });
  });

  it("keeps the edit draft and focuses the reason when the server rejects it", async () => {
    const rejection = "payload.workspace is invalid: the recorded checkpoint expired.";
    const updates = mockRecordedExecution(
      {
        workflowId: "mm:rejected-edit",
        runId: "recorded-run",
        workflowType: "MoonMind.UserWorkflow",
        state: "completed",
        targetRuntime: "codex_cli",
        publishMode: "none",
        inputParameters: {
          targetRuntime: "codex_cli",
          publishMode: "none",
          workflow: {
            instructions: "Draft the summary.",
            runtime: { mode: "codex_cli" },
            publish: { mode: "none" },
          },
        },
        actions: { canEditForRerun: true, canRerun: true },
      },
      () =>
        ({
          ok: false,
          status: 422,
          headers: new Headers({ "Content-Type": "application/json" }),
          json: async () => ({ detail: { code: "invalid_execution_request", message: rejection } }),
          text: async () =>
            JSON.stringify({ detail: { code: "invalid_execution_request", message: rejection } }),
          clone() {
            return this;
          },
        }) as unknown as Response,
    );
    window.history.pushState(
      {},
      "Task Edit",
      "/workflows/new?rerunExecutionId=mm%3Arejected-edit&mode=edit",
    );

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const instructions = (await screen.findByLabelText("Instructions")) as HTMLTextAreaElement;
    await waitFor(() => expect(instructions.value).toBe("Draft the summary."));
    fireEvent.change(instructions, { target: { value: "Draft the revised summary." } });
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    const alert = await screen.findByText(rejection);
    expect(updates).toHaveLength(1);
    await waitFor(() => expect(document.activeElement).toBe(alert));
    expect(instructions.value).toBe("Draft the revised summary.");
  });

  it("does not serialize the primary Skill onto blank added steps", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const primaryStep = (await screen.findByText("Step 1")).closest("section");
    expect(primaryStep).not.toBeNull();
    const primary = primaryStep as HTMLElement;
    fireEvent.change(within(primary).getByLabelText("Instructions"), {
      target: { value: "Break down docs/Design.md." },
    });
    fireEvent.change(within(primary).getByRole("combobox", { name: /skill/i }), {
      target: { value: "moonspec-orchestrate" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const secondStep = (await screen.findByText("Step 2")).closest("section");
    expect(secondStep).not.toBeNull();
    const second = secondStep as HTMLElement;
    const secondSkillInput = within(second).getByRole("combobox", { name: /skill/i }) as HTMLInputElement;
    expect(secondSkillInput.placeholder).toBe("optional Skill name");
    fireEvent.click(within(second).getByRole("button", { name: "Skill info for Step 2" }));
    expect(
      await within(await screen.findByRole("tooltip")).findByText(
        "Skill is optional. Leave blank to run this step without a selected Skill.",
      ),
    ).toBeTruthy();
    fireEvent.change(within(second).getByLabelText("Instructions"), {
      target: { value: "Create GitHub issues from the breakdown." },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const request = latestCreateRequest() as {
      payload?: { task?: { steps?: Array<Record<string, unknown>> } };
    };
    const steps = request.payload?.task?.steps || [];
    expect(steps[0]?.skill).toMatchObject({ id: "moonspec-orchestrate" });
    expect(steps[1]).toMatchObject({
      instructions: "Create GitHub issues from the breakdown.",
    });
    expect(steps[1]?.skill).toBeUndefined();
    expect(steps[1]?.tool).toBeUndefined();
    expect(steps[1]?.type).toBeUndefined();
  });

  it("blocks invalid MM-641 authoring drafts before creating executions", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Implement MM-641 validation." },
    });
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "invalid repo with spaces" },
    });
    fireEvent.change(screen.getByLabelText("Publish Mode"), {
      target: { value: "branch" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        screen.getByText(
          "Repository must be a repository name or Git URL without spaces, embedded credentials, or local paths.",
        ),
      ).toBeTruthy();
    });
    expect(document.activeElement).toBe(screen.getByLabelText("Repository"));
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("disables branch lookup once a defaulted repository is cleared", async () => {
    renderWithClient(
      <WorkflowStartPage
        payload={withDefaultRepository("MoonLadderStudios/MoonMind")}
      />,
    );

    const repoInput = (await screen.findByLabelText(
      "Repository",
    )) as HTMLInputElement;
    await waitFor(() => expect(repoInput.value).toBe("MoonLadderStudios/MoonMind"));
    const branchInput = screen.getByLabelText("Branch") as HTMLInputElement;
    await waitFor(() => expect(branchInput.disabled).toBe(false));
    const lookupsBeforeClear = fetchSpy.mock.calls.length;

    fireEvent.change(repoInput, { target: { value: "" } });

    // A blank Repository is scratch work, so the default is not looked up.
    await waitFor(() => expect(branchInput.disabled).toBe(true));
    expect(
      fetchSpy.mock.calls
        .slice(lookupsBeforeClear)
        .some(([url]) => String(url).startsWith("/api/github/branches")),
    ).toBe(false);
  });

  it("submits non-GitHub repository identities without GitHub shorthand validation", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Work in a nested Git group." },
    });
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "gitlab.example.com/platform/tools/deployer" },
    });
    // Advisory lookup is GitHub-only; manual branch entry stays available.
    const branchInput = screen.getByLabelText("Branch") as HTMLInputElement;
    await waitFor(() => expect(branchInput.disabled).toBe(false));
    fireEvent.change(branchInput, {
      target: { value: "develop" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.repository).toEqual({
      provider: "git",
      repository: { name: "gitlab.example.com/platform/tools/deployer" },
      branch: { name: "develop" },
    });
  });

  it.each([
    "https://user:token@github.com/octo/repo",
    "https://github.com",
    "https://github.com/",
    "/srv/checkouts/repo",
    "file:///srv/checkouts/repo",
  ])("rejects %s as a repository source before submission", async (value) => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Reject unsafe source." },
    });
    fireEvent.change(screen.getByLabelText("Repository"), { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      await screen.findByText(
        "Repository must be a repository name or Git URL without spaces, embedded credentials, or local paths.",
      ),
    ).toBeTruthy();
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  function mockPublishContractCatalogs(): void {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/workflows/skills")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: {
              worker: ["moonspec-orchestrate", "pr-resolver", "custom-self-publisher"],
            },
            legacyItems: [
              {
                id: "custom-self-publisher",
                publishContract: {
                  selfManaged: true,
                  repositoryPublishDisabled: false,
                },
              },
              // The backend declares no publication constraint for this id,
              // so the page must not apply a locally remembered one.
              {
                id: "pr-resolver",
                publishContract: {
                  selfManaged: false,
                  repositoryPublishDisabled: false,
                },
              },
            ],
          }),
        } as Response);
      }
      if (url === "/api/presets") {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [
              {
                slug: "moonspec-orchestrate",
                title: "MoonSpec Orchestrate",
                description: "Ordinary implementation preset.",
              },
              {
                slug: "tracker-only",
                title: "Tracker Only",
                description: "Declares no repository publication.",
                workflowPublish: { mode: "none" },
              },
            ],
          }),
        } as Response);
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });
  }

  it("submits a blank repository source as save-only instead of the publish default", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repoInput = (await screen.findByLabelText(
      "Repository",
    )) as HTMLInputElement;
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;
    expect(publishModeSelect.value).toBe("pr");

    fireEvent.change(repoInput, { target: { value: "" } });
    await waitFor(() => {
      expect(publishModeSelect.value).toBe("none");
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Write a scratch report." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.repository).toBeUndefined();
    expect(payload.publishMode).toBe("none");
    expect((payload.task as Record<string, unknown>).publish).toEqual({
      mode: "none",
    });
  });

  it("keeps an explicitly chosen publish mode for a blank repository source", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repoInput = (await screen.findByLabelText(
      "Repository",
    )) as HTMLInputElement;
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;
    fireEvent.change(publishModeSelect, { target: { value: "branch" } });
    fireEvent.change(repoInput, { target: { value: "" } });

    expect(publishModeSelect.value).toBe("branch");
  });

  it("explains destination publishing for a blank source and recovers the choice when a repository returns", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const repoInput = (await screen.findByLabelText(
      "Repository",
    )) as HTMLInputElement;
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;
    fireEvent.change(publishModeSelect, { target: { value: "pr" } });
    fireEvent.change(repoInput, { target: { value: "" } });

    // The explicit choice stays visible (never silently rewritten), but no
    // destination mode is newly selectable without a repository.
    expect(publishModeSelect.value).toBe("pr");
    expect(
      (screen.getByRole("option", { name: "Branch" }) as HTMLOptionElement)
        .disabled,
    ).toBe(true);
    expect(
      (screen.getByRole("option", { name: "PR" }) as HTMLOptionElement).disabled,
    ).toBe(true);
    const explanation =
      "PR publishing needs a repository. Add one, or choose None to keep results save-only.";
    const publishError = screen.getByText(explanation);
    expect(publishError.classList.contains("error")).toBe(true);
    expect(publishModeSelect.getAttribute("title")).toBe(explanation);
    expect(publishModeSelect.getAttribute("aria-describedby")).toBe(
      publishError.id,
    );

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Publish this work." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => {
      expect(document.activeElement).toBe(repoInput);
    });
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);

    fireEvent.change(repoInput, { target: { value: "octo/repo" } });
    expect(publishModeSelect.value).toBe("pr");
    expect(publishModeSelect.getAttribute("title")).toBe(
      "Opens a pull request on octo/repo.",
    );
    expect(publishError.isConnected).toBe(false);
    expect(publishModeSelect.getAttribute("aria-describedby")).toBeNull();
  });

  it("describes the selected publish mode only in its hover tooltip", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const publishModeSelect = (await screen.findByLabelText(
      "Publish Mode",
    )) as HTMLSelectElement;
    for (const [mode, explanation] of [
      ["pr", "Opens a pull request on MoonLadderStudios/MoonMind."],
      ["none", "Saves results on this workflow; nothing is published."],
      ["branch", "Pushes a branch to MoonLadderStudios/MoonMind."],
      [
        "pr_with_merge_automation",
        "Opens a pull request on MoonLadderStudios/MoonMind and enables merge automation.",
      ],
    ] as const) {
      fireEvent.change(publishModeSelect, { target: { value: mode } });
      expect(publishModeSelect.getAttribute("title")).toBe(explanation);
      expect(publishModeSelect.closest("label")?.getAttribute("title")).toBe(
        explanation,
      );
      expect(screen.queryByText(explanation)).toBeNull();
      expect(publishModeSelect.getAttribute("aria-describedby")).toBeNull();
    }
  });

  it("derives Skill publication defaults from the backend contract", async () => {
    mockPublishContractCatalogs();
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const primaryStep = (await screen.findByText("Step 1")).closest("section");
    expect(primaryStep).not.toBeNull();
    const skillSelect = within(primaryStep as HTMLElement).getByRole(
      "combobox",
      { name: /skill/i },
    );
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;

    fireEvent.change(skillSelect, { target: { value: "custom-self-publisher" } });
    await waitFor(() => {
      expect(publishModeSelect.value).toBe("auto");
    });
    expect(publishModeSelect.getAttribute("title")).toBe(
      "The selected skill decides whether and where to publish.",
    );
    expect(screen.queryByText(
      "The selected skill decides whether and where to publish.",
    )).toBeNull();

    fireEvent.change(skillSelect, { target: { value: "pr-resolver" } });
    await waitFor(() => {
      expect(publishModeSelect.value).toBe("pr");
    });
  });

  it("never rewrites an explicit publish mode from a Skill contract and reports the conflict", async () => {
    mockPublishContractCatalogs();
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const primaryStep = (await screen.findByText("Step 1")).closest("section");
    expect(primaryStep).not.toBeNull();
    const primary = primaryStep as HTMLElement;
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;
    fireEvent.change(publishModeSelect, { target: { value: "branch" } });
    fireEvent.change(within(primary).getByRole("combobox", { name: /skill/i }), {
      target: { value: "custom-self-publisher" },
    });
    fireEvent.change(within(primary).getByLabelText("Instructions"), {
      target: { value: "Repair the selected pull request." },
    });

    await waitFor(() => {
      expect(
        (screen.getByRole("option", { name: "Auto" }) as HTMLOptionElement)
          .disabled,
      ).toBe(false);
    });
    expect(publishModeSelect.value).toBe("branch");

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    expect(
      await screen.findByText(
        /Publish mode branch is not available for skill 'custom-self-publisher'/,
      ),
    ).toBeTruthy();
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("applies a preset's declared publication only until the operator chooses", async () => {
    mockPublishContractCatalogs();
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const stepPresetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(stepPresetSelect.options).some(
          (option) => option.text === "Tracker Only",
        ),
      ).toBe(true);
    });
    const publishModeSelect = screen.getByLabelText(
      "Publish Mode",
    ) as HTMLSelectElement;
    expect(publishModeSelect.value).toBe("pr");

    fireEvent.change(stepPresetSelect, {
      target: { value: "tracker-only" },
    });
    await waitFor(() => {
      expect(publishModeSelect.value).toBe("none");
    });

    fireEvent.change(publishModeSelect, { target: { value: "pr" } });
    fireEvent.change(stepPresetSelect, {
      target: { value: "moonspec-orchestrate" },
    });
    fireEvent.change(stepPresetSelect, {
      target: { value: "tracker-only" },
    });
    expect(publishModeSelect.value).toBe("pr");
  });

  it("submits a combined valid MM-641 draft without targetBranch", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const submitSection = document.querySelector<HTMLElement>(
      '[data-canonical-create-section="Submit"]',
    );
    const repoInput = await screen.findByLabelText("Repository");
    const branchInput = screen.getByLabelText("Branch");
    const publishModeSelect = screen.getByLabelText("Publish Mode");
    expect(repoInput.closest('[data-canonical-create-section="Submit"]')).toBe(
      submitSection,
    );
    expect(branchInput.closest('[data-canonical-create-section="Submit"]')).toBe(
      submitSection,
    );
    expect(
      publishModeSelect.closest('[data-canonical-create-section="Submit"]'),
    ).toBe(submitSection);

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Implement MM-641 from the Jira preset brief." },
    });
    fireEvent.change(repoInput, {
      target: { value: "MoonLadderStudios/MoonMind" },
    });
    await waitFor(() => {
      expect((branchInput as HTMLInputElement).disabled).toBe(false);
    });
    fireEvent.change(branchInput, {
      target: { value: "feature/mm-641-create-page" },
    });
    fireEvent.change(publishModeSelect, { target: { value: "branch" } });
    // Selecting a prerequisite from the dropdown adds it directly; there is no
    // separate "Add dependency" button.
    fireEvent.change(screen.getByRole("combobox", { name: "Prerequisite" }), {
      target: { value: "mm:dep-641" },
    });
    await waitFor(() => {
      expect(
        within(document.getElementById("queue-dependency-list") as HTMLElement).getByText(
          "Prepare MM-641 source brief",
        ),
      ).toBeTruthy();
    });
    const step = (await screen.findByText("Step 1")).closest("section");
    expect(step).not.toBeNull();
    fireEvent.change(within(step as HTMLElement).getByLabelText("Instructions"), {
      target: { value: "Move repository branch publish controls into Steps." },
    });
    fireEvent.change(
      within(step as HTMLElement).getByLabelText("Step 1 attachment file picker"),
      {
        target: {
          files: [new File(["wireframe"], "mm641.png", { type: "image/png" })],
        },
      },
    );

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest();
    const task = (request.payload as { task: Record<string, unknown> }).task;
    expect(task.instructions).toBe(
      "Move repository branch publish controls into Steps.",
    );
    expect(task.git).toBeUndefined();
    // No connection is selected on Create, so the deployment default is
    // derived server-side rather than hard-coded by the page.
    expect((request.payload as Record<string, unknown>).repository).toEqual({
      provider: "git",
      repository: { name: "MoonLadderStudios/MoonMind" },
      branch: { name: "feature/mm-641-create-page" },
    });
    expect(task.publish).toEqual({ mode: "branch" });
    expect(task.dependsOn).toEqual(["mm:dep-641"]);
    expect((task.steps as Array<Record<string, unknown>>)[0]).toMatchObject({
      instructions: "Move repository branch publish controls into Steps.",
      inputAttachments: [
        {
          artifactId: "art-mm641",
          filename: "mm641.png",
          contentType: "image/png",
        },
      ],
    });
    expect(JSON.stringify(task)).not.toContain("targetBranch");
    expect(JSON.stringify(task)).not.toContain("startingBranch");
  });

  it("lets users paste a branch while branch options are still loading", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/github/branches")) {
        return new Promise<Response>(() => {});
      }
      return defaultFetch?.(input, init) as ReturnType<typeof fetch>;
    });

    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const branchInput = (await screen.findByLabelText(
      "Branch",
    )) as HTMLInputElement;

    await waitFor(() => {
      expect(branchInput.getAttribute("placeholder")).toBe("Loading branches...");
      expect(branchInput.disabled).toBe(false);
    });

    fireEvent.change(branchInput, {
      target: { value: "feature/pasted-while-loading" },
    });
    expect(branchInput.value).toBe("feature/pasted-while-loading");

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Use a branch pasted while options are loading." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const request = latestCreateRequest();
    const task = (request.payload as { task: Record<string, unknown> }).task;
    expect(task.git).toBeUndefined();
    // No connection is selected on Create, so the deployment default is
    // derived server-side rather than hard-coded by the page.
    expect((request.payload as Record<string, unknown>).repository).toEqual({
      provider: "git",
      repository: { name: "MoonLadderStudios/MoonMind" },
      branch: { name: "feature/pasted-while-loading" },
    });
  });

});

describe("Task Create submit arrow animation", () => {
  beforeEach(() => {
    window.history.pushState({}, "", "/workflows/new");
  });

  it("keeps submission controls usable without installing a document snapshot renderer", async () => {
    const { unmount } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    try {
      const start = await screen.findByRole("button", { name: "Start Workflow" });
      const bar = screen.getByRole("group", { name: "Workflow submission controls" });
      for (const label of ["Repository", "Branch", "Publish Mode"]) {
        const control = within(bar).getByLabelText(label);
        control.focus();
        expect(document.activeElement).toBe(control);
      }
      expect(within(bar).getByRole("button", { name: "Start Workflow" })).toBe(start);
      expect(window).not.toHaveProperty("html2canvas");
      expect(window).not.toHaveProperty("liquidGL");
    } finally {
      unmount();
    }
  });

  // Submit interaction is covered in createValidationFeedback.browser.test.tsx.

  it("renders both the create arrow and check glyphs so the click can morph between them", async () => {
    let scheduledArrowClear: (() => void) | null = null;
    const originalSetTimeout = window.setTimeout.bind(window);
    const setTimeoutSpy = vi
      .spyOn(window, "setTimeout")
      .mockImplementation((handler: TimerHandler, timeout?: number, ...args) => {
        if (timeout === 230) {
          scheduledArrowClear = () => {
            if (typeof handler === "function") {
              handler(...args);
            }
          };
          return 1;
        }
        return originalSetTimeout(handler, timeout, ...args);
      });
    const { unmount } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    try {
      const createButton = await screen.findByRole("button", {
        name: "Start Workflow",
      });
      const arrowWrapper = createButton.querySelector<HTMLElement>(
        "[data-submit-arrow='right']",
      );
      expect(arrowWrapper).not.toBeNull();
      expect(
        arrowWrapper?.querySelector("[data-submit-icon='arrow']"),
      ).not.toBeNull();
      const check = arrowWrapper?.querySelector<HTMLElement>(
        "[data-submit-icon='check']",
      );
      expect(check).not.toBeNull();
      expect(check?.classList.contains("queue-submit-primary-arrow-glyph")).toBe(
        true,
      );
      expect(
        check?.classList.contains("queue-submit-primary-arrow-glyph--check"),
      ).toBe(true);

      fireEvent.pointerDown(createButton, { button: 0 });
      await waitFor(() => {
        expect(
          createButton.classList.contains("queue-submit-primary--arrow-exit"),
        ).toBe(true);
      });

      // A long press keeps the check until release; only a release that
      // does not submit morphs back to the arrow.
      act(() => {
        scheduledArrowClear?.();
      });
      expect(
        createButton.classList.contains("queue-submit-primary--arrow-exit"),
      ).toBe(true);
      scheduledArrowClear = null;
      fireEvent.pointerLeave(createButton);
      expect(scheduledArrowClear).not.toBeNull();
      act(() => {
        scheduledArrowClear?.();
      });
      expect(
        createButton.classList.contains("queue-submit-primary--arrow-exit"),
      ).toBe(false);
    } finally {
      unmount();
      setTimeoutSpy.mockRestore();
    }
  });

  it("launches a glowing ring outside the submit bar when Start is pressed", async () => {
    const { unmount } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    try {
      const createButton = await screen.findByRole("button", {
        name: "Start Workflow",
      });
      expect(createButton.classList.contains("queue-submit-primary--launch")).toBe(
        true,
      );
      expect(document.querySelector(".queue-submit-primary-ripple")).toBeNull();

      fireEvent.pointerDown(createButton, { button: 0 });

      const ripple = await waitFor(() => {
        const element = document.querySelector<HTMLElement>(
          ".queue-submit-primary-ripple",
        );
        expect(element).not.toBeNull();
        return element as HTMLElement;
      });
      // Portaled to the body so the liquid-glass bar's overflow cannot clip it.
      expect(createButton.closest(".queue-floating-bar")?.contains(ripple)).toBe(
        false,
      );
      expect(ripple.closest("[aria-hidden='true']")).not.toBeNull();
    } finally {
      unmount();
    }
  });

  it("keeps the create arrow exited after submit until navigation", async () => {
    let resolveExecution: (response: Response) => void = () => {};
    let scheduledArrowClear: (() => void) | null = null;
    const originalSetTimeout = window.setTimeout.bind(window);
    const setTimeoutSpy = vi
      .spyOn(window, "setTimeout")
      .mockImplementation((handler: TimerHandler, timeout?: number, ...args) => {
        if (timeout === 230) {
          scheduledArrowClear = () => {
            if (typeof handler === "function") {
              handler(...args);
            }
          };
          return 1;
        }
        return originalSetTimeout(handler, timeout, ...args);
      });
    const fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        switch (true) {
          case url.startsWith("/api/workflows/skills"):
            return Promise.resolve({
              ok: true,
              json: async () => ({ items: { worker: ["speckit-orchestrate"] } }),
            } as Response);
          case (url === "/api/presets"):
            return Promise.resolve({
              ok: true,
              json: async () => ({ items: [] }),
            } as Response);
          case url.startsWith("/api/v1/provider-profiles"):
            return Promise.resolve({
              ok: true,
              json: async () => [],
            } as Response);
          case url.startsWith("/api/github/branches"):
            return Promise.resolve(defaultBranchOptionsResponse());
          case url === "/api/executions":
            return new Promise<Response>((resolve) => {
              resolveExecution = resolve;
            });
          default:
            return Promise.resolve({
              ok: true,
              json: async () => ({}),
            } as Response);
        }
      });
    const { unmount } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    try {
      fireEvent.change(await screen.findByLabelText("Instructions"), {
        target: { value: "Run end-to-end regression flow." },
      });

      const createButton = screen.getByRole("button", { name: "Start Workflow" });
      const arrow = createButton.querySelector<HTMLElement>(
        "[data-submit-arrow='right']",
      );
      expect(arrow).not.toBeNull();

      fireEvent.pointerDown(createButton, { button: 0 });
      await waitFor(() => {
        expect(
          createButton.classList.contains("queue-submit-primary--arrow-exit"),
        ).toBe(true);
      });

      fireEvent.pointerUp(createButton, { button: 0 });
      fireEvent.click(createButton);

      // The release's revert and the morph's end land while submit is still
      // running its pre-request checks; the check must not flip back to the
      // arrow and then return.
      expect(scheduledArrowClear).not.toBeNull();
      act(() => {
        scheduledArrowClear?.();
      });
      fireEvent.animationEnd(
        arrow!.querySelector("[data-submit-icon='check']")!,
      );
      expect(
        createButton.classList.contains("queue-submit-primary--arrow-exit"),
      ).toBe(true);

      await waitFor(() => {
        expect(fetchSpy).toHaveBeenCalledWith(
          "/api/executions",
          expect.objectContaining({
            method: "POST",
          }),
        );
        expect(createButton.getAttribute("aria-busy")).toBe("true");
        expect(
          createButton.classList.contains("queue-submit-primary--arrow-exit"),
        ).toBe(true);
      });

      // The in-flight control is aria-disabled, so another press must not
      // acknowledge a second launch with a fresh ring.
      const firstRipple = document.querySelector(".queue-submit-primary-ripple");
      expect(firstRipple).not.toBeNull();
      fireEvent.pointerDown(createButton, { button: 0 });
      expect(document.querySelector(".queue-submit-primary-ripple")).toBe(
        firstRipple,
      );

      resolveExecution(
        new Response(
          JSON.stringify({
            workflowId: "mm:workflow-123",
            runId: "run-123",
            namespace: "moonmind",
            redirectPath: "/workflows/mm:workflow-123?source=temporal",
          }),
          {
            status: 201,
            headers: {
              "Content-Type": "application/json",
            },
          },
        ),
      );

      await waitFor(() => {
        expect(navigateTo).toHaveBeenCalledWith(
          "/workflows/mm:workflow-123?source=temporal",
        );
        expect(
          createButton.classList.contains("queue-submit-primary--arrow-exit"),
        ).toBe(true);
      });
    } finally {
      unmount();
      fetchSpy.mockRestore();
      setTimeoutSpy.mockRestore();
      vi.mocked(navigateTo).mockReset();
    }
  });

  it("clears submit busy state when navigation throws after task creation", async () => {
    const fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        switch (true) {
          case url.startsWith("/api/workflows/skills"):
            return Promise.resolve({
              ok: true,
              json: async () => ({ items: { worker: ["speckit-orchestrate"] } }),
            } as Response);
          case (url === "/api/presets"):
            return Promise.resolve({
              ok: true,
              json: async () => ({ items: [] }),
            } as Response);
          case url.startsWith("/api/v1/provider-profiles"):
            return Promise.resolve({
              ok: true,
              json: async () => [],
            } as Response);
          case url.startsWith("/api/github/branches"):
            return Promise.resolve(defaultBranchOptionsResponse());
          case url === "/api/executions":
            return Promise.resolve(
              new Response(
                JSON.stringify({
                  workflowId: "mm:workflow-123",
                  runId: "run-123",
                  namespace: "moonmind",
                  redirectPath: "/workflows/mm:workflow-123?source=temporal",
                }),
                {
                  status: 201,
                  headers: {
                    "Content-Type": "application/json",
                  },
                },
              ),
            );
          default:
            return Promise.resolve({
              ok: true,
              json: async () => ({}),
            } as Response);
        }
      });
    vi.mocked(navigateTo).mockImplementation(() => {
      throw new Error("Navigation blocked.");
    });
    const { unmount } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    try {
      fireEvent.change(await screen.findByLabelText("Instructions"), {
        target: { value: "Run end-to-end regression flow." },
      });

      const createButton = screen.getByRole("button", { name: "Start Workflow" });
      fireEvent.click(createButton);

      await waitFor(() => {
        expect(navigateTo).toHaveBeenCalledWith(
          "/workflows/mm:workflow-123?source=temporal",
        );
        expect(createButton.getAttribute("aria-busy")).toBe("false");
        expect(
          createButton.classList.contains("queue-submit-primary--arrow-exit"),
        ).toBe(false);
      });
      expect(screen.getByText(/Workflow was started.*Navigation blocked/)).toBeTruthy();
      expect(screen.getByRole("link", { name: "Open accepted result" }).getAttribute("href")).toBe("/workflows/mm:workflow-123?source=temporal");
      fireEvent.click(createButton);
      await waitFor(() => expect(navigateTo).toHaveBeenCalledTimes(2));
      expect(fetchSpy.mock.calls.filter(([url, init]) => url === "/api/executions" && init?.method === "POST")).toHaveLength(1);
    } finally {
      unmount();
      fetchSpy.mockRestore();
      vi.mocked(navigateTo).mockReset();
    }
  });
});

describe("Task Create MM-578 Preset expansion", () => {
  let fetchSpy: MockInstance;

  it("loads the instance preset catalog once without human scope parameters", async () => {
    const previousFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, { items: [{ slug: "instance-demo", title: "Instance Demo", description: "Shared instance preset" }] }],
    ], (_url, init, input) => previousFetch!(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    selectStepType((await screen.findByText("Step 1")).closest("section") as HTMLElement, "Preset");
    expect(await screen.findByRole("option", { name: "Instance Demo" })).toBeTruthy();
    const catalogCalls = fetchSpy.mock.calls.filter(([url]) => String(url).split("?")[0] === "/api/presets");
    expect(catalogCalls.map(([url]) => String(url))).toEqual(["/api/presets"]);
  });


  function latestCreateRequest(): Record<string, unknown> {
    const call = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    expect(call).toBeTruthy();
    return JSON.parse(String(call?.[1]?.body || "{}")) as Record<
      string,
      unknown
    >;
  }

  async function chooseMm578Preset(step: HTMLElement) {
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "mm-578-preset" },
    });
    await waitFor(() => {
      expect(within(step).getByLabelText("Jira Issue Key")).toBeTruthy();
    });
  }

  function latestCreateTaskSteps(): Array<Record<string, unknown>> {
    const request = latestCreateRequest() as {
      payload?: { task?: { steps?: Array<Record<string, unknown>> } };
    };
    return request.payload?.task?.steps || [];
  }

  function mockMm578PresetFetch(input: RequestInfo | URL): Promise<Response> {
    const url = String(input);
    if (url.startsWith("/api/workflows/skills")) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          items: { worker: ["moonspec-orchestrate"] },
        }),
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
    if (url === "/api/presets") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          items: [
            {
              slug: "mm-578-preset",
              title: "MM-578 Preset",
              description: "Expand Preset steps.",
              latestVersion: "1",
              version: "1",
              inputs: [
                {
                  name: "issue_key",
                  label: "Jira Issue Key",
                  type: "text",
                  required: true,
                },
              ],
            },
          ],
        }),
      } as Response);
    }
    if (url === "/api/presets/mm-578-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "mm-578-preset",
          title: "MM-578 Preset",
          description: "Expand Preset steps.",
          latestVersion: "1",
          version: "1",
          inputs: [
            {
              name: "issue_key",
              label: "Jira Issue Key",
              type: "text",
              required: true,
            },
          ],
        }),
      } as Response);
    }
    if (
      (url === "/api/presets/mm-578-preset:expand")
    ) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          steps: [
            {
              id: "tpl:mm-578-preset:1:01",
              title: "Fetch Jira issue",
              instructions: "Fetch MM-578.",
              repositoryOperation: "read",
              tool: {
                type: "tool",
                id: "jira.get_issue",
                inputs: { issueKey: "MM-578" },
              },
              source: {
                kind: "preset-derived",
                presetId: "mm-578-preset",
                presetDigest: "digest-1",
                includePath: ["root", "fetch"],
                originalStepId: "fetch-jira-issue",
              },
            },
            {
              id: "tpl:mm-578-preset:1:02",
              title: "Implement preset story",
              instructions: "Implement MM-578.",
              repositoryOperation: "write",
              annotations: {
                issueImplementRole: "moonspec-remediation-loop",
                remediationLoop: {
                  hardMaxAttempts: 6,
                  remediationTool: { selectedSkill: "remediate-issue" },
                  verificationTool: { selectedSkill: "moonspec-verify" },
                },
              },
              skill: {
                id: "moonspec-orchestrate",
                args: { issueKey: "MM-578" },
              },
              source: {
                kind: "preset-derived",
                presetId: "mm-578-preset",
                presetDigest: "digest-1",
                includePath: ["root", "implement"],
                originalStepId: "implement-preset-story",
              },
            },
          ],
          appliedTemplate: {
            slug: "mm-578-preset",
            version: "1",
            stepIds: [
              "tpl:mm-578-preset:1:01",
              "tpl:mm-578-preset:1:02",
            ],
            composition: {
              slug: "mm-578-preset",
              version: "1",
              path: ["mm-578-preset"],
              stepIds: [
                "tpl:mm-578-preset:1:01",
                "tpl:mm-578-preset:1:02",
              ],
              includes: [],
            },
            authoredPresets: [
              {
                presetSlug: "mm-578-preset",
                presetDigest: "digest-1",
                includePath: ["mm-578-preset"],
              },
            ],
          },
          capabilities: ["jira"],
          warnings: ["Generated steps should be reviewed before apply."],
        }),
      } as Response);
    }
    if (url.startsWith("/api/v1/provider-profiles")) {
      return Promise.resolve({
        ok: true,
        json: async () => [
          {
            profile_id: "profile:codex-default",
            account_label: "Codex Default",
            is_default: true,
          },
        ],
      } as Response);
    }
    if (url.startsWith("/api/executions?")) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ items: [] }),
      } as Response);
    }
    if (url === "/api/executions/mm%3Aauto-preset-edit?source=temporal") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          workflowId: "mm:auto-preset-edit",
          runId: "recorded-run",
          workflowType: "MoonMind.UserWorkflow",
          state: "completed",
          targetRuntime: "codex_cli",
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
          publishMode: "pr",
          inputParameters: {
            targetRuntime: "codex_cli",
            repository: "MoonLadderStudios/MoonMind",
            branch: "main",
            workflow: {
              instructions: "Edit a trusted preset draft.",
              runtime: { mode: "codex_cli" },
              publish: { mode: "pr" },
              steps: [
                {
                  id: "preset-step",
                  title: "Preset",
                  stepType: "preset",
                  instructions: "Expand MM-578 during update.",
                  preset: {
                    id: "mm-578-preset",
                    slug: "mm-578-preset",
                    version: "1",
                    inputs: { issue_key: "MM-578" },
                  },
                },
              ],
            },
          },
          actions: {
            canEditForRerun: true,
            canRerun: true,
          },
        }),
      } as Response);
    }
    if (
      url ===
      "/api/executions/mm%3Acanonical-preset-edit?source=temporal"
    ) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          workflowId: "mm:canonical-preset-edit",
          runId: "recorded-run",
          workflowType: "MoonMind.UserWorkflow",
          state: "completed",
          targetRuntime: "codex_cli",
          repository: "MoonLadderStudios/MoonMind",
          branch: "main",
          publishMode: "pr",
          inputParameters: {
            targetRuntime: "codex_cli",
            repository: "MoonLadderStudios/MoonMind",
            branch: "main",
            workflow: {
              instructions: "Run Jira Implement for MM-901.",
              runtime: { mode: "codex_cli" },
              publish: { mode: "pr" },
              taskTemplate: {
                slug: "jira-implement",
              },
              appliedStepTemplates: [
                {
                  slug: "jira-implement",
                  stepIds: [
                    "tpl:jira-implement:1:01",
                    "tpl:jira-implement:1:02",
                  ],
                },
              ],
              steps: [
                {
                  id: "tpl:jira-implement:1:01",
                  title: "Fetch Jira issue",
                  instructions: "Fetch MM-901.",
                  tool: {
                    type: "tool",
                    id: "jira.get_issue",
                    inputs: { issueKey: "MM-901" },
                  },
                },
                {
                  id: "tpl:jira-implement:1:02",
                  title: "Implement preset story",
                  instructions: "Implement MM-901.",
                  skill: {
                    id: "moonspec-orchestrate",
                    args: { issueKey: "MM-901" },
                  },
                },
              ],
            },
          },
          actions: {
            canEditForRerun: true,
            canRerun: true,
          },
        }),
      } as Response);
    }
    if (url === "/api/executions") {
      return Promise.resolve({
        ok: true,
        json: async () => ({ workflowId: "mm:workflow-578" }),
      } as Response);
    }
    if (url === "/api/executions/mm%3Aauto-preset-edit/update") {
      return Promise.resolve({
        ok: true,
        json: async () => ({ execution: { workflowId: "mm:auto-preset-edit" } }),
      } as Response);
    }
    if (url === "/api/executions/mm%3Acanonical-preset-edit/update") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          execution: { workflowId: "mm:canonical-preset-edit" },
        }),
      } as Response);
    }
    return Promise.resolve({
      ok: false,
      status: 404,
      text: async () => `Unhandled fetch ${url}`,
    } as Response);
  }

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(mockMm578PresetFetch);
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("carries submit-time preset workflow publish policy into execution creation", async () => {
    const workflowPublish = {
      mode: "none",
      mergeAutomation: {
        enabled: true,
        checks: "required",
        automatedReview: "required",
        mergeMethod: "squash",
        finishMode: "fix_only",
        reviewLoop: {
          enabled: true,
          provider: "codex",
          requestMode: "pr_comment",
          requireFreshReviewForEveryHead: true,
          requestAfterRemediation: true,
          maxCycles: 5,
          maxConsecutiveNoProgressCycles: 2,
        },
        timeouts: {
          fallbackPollSeconds: 60,
          expireAfterSeconds: 86400,
        },
      },
    };
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "pr-review-resolve",
            title: "Fix and Review Loop",
            description: "Resolve and review an existing pull request.",
            presetDigest: "digest-pr-review-resolve",
            inputs: [
              {
                name: "pull_request",
                label: "Pull Request",
                type: "text",
                required: true,
              },
            ],
          },
        ],
      }],
      [/^\/api\/presets\/pr-review-resolve$/, {
        slug: "pr-review-resolve",
        title: "Fix and Review Loop",
        description: "Resolve and review an existing pull request.",
        presetDigest: "digest-pr-review-resolve",
        inputs: [
          {
            name: "pull_request",
            label: "Pull Request",
            type: "text",
            required: true,
          },
        ],
      }],
      [/^\/api\/presets\/pr-review-resolve:expand$/, () => ({
        steps: [
          {
            id: "tpl:pr-review-resolve:01:replay",
            title: "Resolve target pull request",
            type: "tool",
            repositoryOperation: "read",
            instructions: "Resolve pull request 242.",
            tool: {
              type: "tool",
              id: "github.resolve_pull_request_target",
              inputs: {
                repository: "MoonLadderStudios/MoonMind",
                pullRequest: "242",
              },
            },
          },
        ],
        publish: workflowPublish,
        appliedTemplate: {
          slug: "pr-review-resolve",
          presetDigest: "digest-pr-review-resolve",
          inputs: { pull_request: "242" },
          stepIds: ["tpl:pr-review-resolve:01:replay"],
        },
        capabilities: ["git", "gh"],
        warnings: [],
      })],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(presetSelect.options).some(
          (option) => option.value === "pr-review-resolve",
        ),
      ).toBe(true);
    });
    fireEvent.change(presetSelect, {
      target: { value: "pr-review-resolve" },
    });
    fireEvent.change(await within(step).findByLabelText("Pull Request"), {
      target: { value: "242" },
    });

    // Reproduce the escaped failure path: submit without manually expanding.
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        publishMode?: string;
        mergeAutomation?: Record<string, unknown>;
        task: {
          publish?: Record<string, unknown>;
          appliedStepTemplates?: Array<Record<string, unknown>>;
        };
      };
    };
    expect(request.payload.publishMode).toBe("none");
    expect(request.payload).not.toHaveProperty("mergeAutomation");
    expect(request.payload.task.publish).toEqual(workflowPublish);
    expect(request.payload.task.appliedStepTemplates?.[0]).not.toHaveProperty(
      "workflowPublish",
    );
  });

  it("explains a submit-time preset publish policy that needs the cleared repository", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "open-pr",
            title: "Open PR",
            description: "Implement and open a pull request.",
            presetDigest: "digest-open-pr",
            inputs: [],
          },
        ],
      }],
      [/^\/api\/presets\/open-pr$/, {
        slug: "open-pr",
        title: "Open PR",
        description: "Implement and open a pull request.",
        presetDigest: "digest-open-pr",
        inputs: [],
      }],
      [/^\/api\/presets\/open-pr:expand$/, {
        steps: [
          {
            id: "tpl:open-pr:01",
            title: "Implement",
            instructions: "Implement the change.",
          },
        ],
        publish: { mode: "pr" },
        appliedTemplate: {
          slug: "open-pr",
          presetDigest: "digest-open-pr",
          inputs: {},
          stepIds: ["tpl:open-pr:01"],
        },
        capabilities: ["git"],
        warnings: [],
      }],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(presetSelect.options).some(
          (option) => option.value === "open-pr",
        ),
      ).toBe(true);
    });
    fireEvent.change(presetSelect, { target: { value: "open-pr" } });
    const repoInput = screen.getByLabelText("Repository") as HTMLInputElement;
    fireEvent.change(repoInput, { target: { value: "" } });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      await screen.findByText(
        "PR publishing needs a repository. Add one, or choose None to keep results save-only.",
      ),
    ).toBeTruthy();
    // Validation text can render before the invalid-field focus effect runs.
    await waitFor(() => {
      expect(document.activeElement).toBe(repoInput);
    });
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("keeps an edited publish mode over a submit-time preset publish policy", async () => {
    let expansionCount = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/presets/mm-578-preset:expand") {
        expansionCount += 1;
        return Promise.resolve({
          ok: true,
          json: async () => ({
            steps: [
              {
                id: "tpl:mm-578-preset:edited-publish:1",
                title: "Expanded preset",
                type: "tool",
                repositoryOperation: "read",
                instructions: "Resolve preset.",
                tool: {
                  type: "tool",
                  id: "github.resolve_pull_request_target",
                  inputs: { pullRequest: "3974" },
                },
              },
            ],
            // A publish-nothing preset: without an override its children own
            // every repository side effect.
            publish: { mode: "none" },
            appliedTemplate: {
              slug: "mm-578-preset",
              presetDigest: "digest-1",
              stepIds: ["tpl:mm-578-preset:edited-publish:1"],
            },
            capabilities: ["gh"],
            warnings: [],
          }),
        } as Response);
      }
      return mockMm578PresetFetch(input);
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(step);

    // The operator changes the visible control and then starts without
    // expanding, so expansion runs at submit time. The explicit choice must not
    // be silently replaced by the preset annotation.
    fireEvent.change(screen.getByLabelText("Publish Mode"), {
      target: { value: "pr" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        publishMode?: string;
        task: { publish?: Record<string, unknown> };
      };
    };
    expect(expansionCount).toBe(1);
    expect(request.payload.publishMode).toBe("pr");
    expect(request.payload.task.publish).toEqual({ mode: "pr" });
  });

  it("preserves a publish override when a later submit-time preset has no policy", async () => {
    const workflowPublish = {
      mode: "pr",
      mergeAutomation: { enabled: true },
    };
    let expansionCount = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (
        (url === "/api/presets/mm-578-preset:expand")
      ) {
        expansionCount += 1;
        const stepId = `tpl:mm-578-preset:override:${expansionCount}`;
        return Promise.resolve({
          ok: true,
          json: async () => ({
            steps: [
              {
                id: stepId,
                title: `Expanded preset ${expansionCount}`,
                type: "tool",
                repositoryOperation: "read",
                instructions: `Resolve preset ${expansionCount}.`,
                tool: {
                  type: "tool",
                  id: "github.resolve_pull_request_target",
                  inputs: { pullRequest: "3783" },
                },
              },
            ],
            ...(expansionCount === 1 ? { publish: workflowPublish } : {}),
            appliedTemplate: {
              slug: "mm-578-preset",
              presetDigest: "digest-1",
              stepIds: [stepId],
            },
            capabilities: ["gh"],
            warnings: [],
          }),
        } as Response);
      }
      return mockMm578PresetFetch(input);
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const firstStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(firstStep);
    fireEvent.click(within(firstStep).getByRole("button", { name: "Expand" }));
    expect(await screen.findByDisplayValue("Resolve preset 1.")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Publish Mode"), {
      target: { value: "branch" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const secondStep = (await screen.findByText("Step 2")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(secondStep);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        publishMode?: string;
        mergeAutomation?: Record<string, unknown>;
        task: { publish?: Record<string, unknown> };
      };
    };
    expect(expansionCount).toBe(2);
    expect(request.payload.publishMode).toBe("branch");
    expect(request.payload).not.toHaveProperty("mergeAutomation");
    expect(request.payload.task.publish).toEqual({ mode: "branch" });
  });

  it("submits Jira Implement preset runs with the executable first-step skill", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "jira-implement",
            title: "Jira Implement",
            description: "Run MoonSpec from a Jira issue.",
            latestVersion: "1",
            version: "1",
          },
        ],
      }],
      [/^\/api\/presets\/jira-implement$/, {
        slug: "jira-implement",
        title: "Jira Implement",
        description: "Run MoonSpec from a Jira issue.",
        latestVersion: "1",
        version: "1",
        inputs: [
          {
            name: "jira_issue_key",
            label: "Jira Issue Key",
            type: "text",
            required: true,
          },
        ],
      }],
      [/^\/api\/presets\/jira-implement:expand$/, {
        steps: [
          {
            id: "tpl:jira-implement:1:01",
            title: "Move Jira issue",
            instructions: "Transition THOR-352 to In Progress.",
            skill: { id: "jira-issue-updater", args: {} },
          },
        ],
        appliedTemplate: {
          slug: "jira-implement",
          version: "1",
          inputs: { jira_issue_key: "THOR-352" },
          stepIds: ["tpl:jira-implement:1:01"],
        },
        warnings: [],
      }],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(presetSelect.options).some(
          (option) => option.text === "Jira Implement",
        ),
      ).toBe(true);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-implement" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    expect(
      await screen.findByDisplayValue("Transition THOR-352 to In Progress."),
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest();
    const payload = request.payload as Record<string, unknown>;
    const task = payload.task as Record<string, unknown>;
    expect(payload.publishMode).toBe("pr");
    expect(task.publish).toEqual({ mode: "pr" });
    expect(task.tool).toMatchObject({ type: "skill", name: "jira-issue-updater" });
    expect(task.skill).toMatchObject({ id: "jira-issue-updater" });
    expect(task.skills).toEqual({ include: [{ name: "jira-issue-updater" }] });
    expect(task.appliedStepTemplates).toEqual([
      expect.objectContaining({ slug: "jira-implement" }),
    ]);
  });

  it("defaults parent publish mode to none when selecting Breakdown and Jira Implement as a Preset step", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "jira-breakdown-implement",
            title: "Breakdown and Jira Implement",
            description: "Create dependent Jira Implement tasks.",
            latestVersion: "1",
            version: "1",
            workflowPublish: { mode: "none" },
          },
        ],
      }],
      [/^\/api\/presets\/jira-breakdown-implement$/, {
        slug: "jira-breakdown-implement",
        title: "Breakdown and Jira Implement",
        description: "Create dependent Jira Implement tasks.",
        latestVersion: "1",
        version: "1",
        inputs: [
          {
            name: "feature_request",
            label: "Declarative Design Path or Text",
            type: "markdown",
            required: true,
          },
          {
            name: "publish_mode",
            label: "Publish Mode",
            type: "enum",
            required: true,
            default: "pr_with_merge_automation",
            options: ["pr", "pr_with_merge_automation"],
          },
        ],
      }],
      [/^\/api\/presets\/jira-breakdown-implement:expand$/, {
        steps: [
          {
            id: "tpl:jira-breakdown-implement:1:01",
            title: "Break down preferred source input",
            instructions: "Break down the feature request.",
            skill: { id: "moonspec-breakdown", args: {} },
          },
          {
            id: "tpl:jira-breakdown-implement:1:02",
            title: "Create Jira stories",
            instructions: "Create Jira stories.",
            skill: { id: "story.create_jira_issues", args: {} },
          },
          {
            id: "tpl:jira-breakdown-implement:1:03",
            title: "Create dependent Jira Implement tasks",
            instructions: "Create one Jira Implement task per story.",
            skill: { id: "story.create_jira_implement_tasks", args: {} },
            jiraOrchestration: {
              task: {
                repository: "MoonLadderStudios/MoonMind",
                runtime: { mode: "codex_cli" },
                publish: {
                  mode: "pr",
                  mergeAutomation: { enabled: true },
                },
              },
            },
          },
        ],
        appliedTemplate: {
          slug: "jira-breakdown-implement",
          version: "1",
        },
        capabilities: ["git"],
        warnings: [],
      }],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const taskPublishSelect = () =>
      screen
        .getAllByLabelText("Publish Mode")
        .find(
          (element): element is HTMLSelectElement =>
            element instanceof HTMLSelectElement &&
            element.getAttribute("name") === "publishMode",
        ) as HTMLSelectElement;

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Break down and implement MM-600." },
    });
    selectStepType(step, "Preset");
    const stepPresetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(stepPresetSelect.options).some(
          (option) =>
            option.text === "Breakdown and Jira Implement",
        ),
      ).toBe(true);
    });

    expect(taskPublishSelect().value).toBe("pr");
    fireEvent.change(stepPresetSelect, {
      target: { value: "jira-breakdown-implement" },
    });

    await waitFor(() => {
      expect(taskPublishSelect().value).toBe("none");
    });
    expect(taskPublishSelect().disabled).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest();
    const payload = request.payload as Record<string, unknown>;
    const task = payload.task as Record<string, unknown>;
    expect(payload.publishMode).toBe("none");
    expect(payload).not.toHaveProperty("mergeAutomation");
    expect(task.publish).toMatchObject({ mode: "none" });
    expect(
      ((task.steps as Array<Record<string, unknown>>)[2]?.jiraOrchestration as {
        task?: { publish?: Record<string, unknown> };
      }).task?.publish,
    ).toEqual({ mode: "pr", mergeAutomation: { enabled: true } });
  });

  it("preserves GitHub orchestration runtime metadata from preset expansion", async () => {
    const githubOrchestration = {
      task: {
        repository: "MoonLadderStudios/Tactics",
        runtime: { mode: "codex_cli" },
        publish: {
          mode: "pr",
          mergeAutomation: { enabled: true },
        },
      },
    };
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "github-issue-breakdown-implement",
            title: "GitHub Issue Breakdown and Implement",
            description: "Create dependent GitHub issue workflows.",
            latestVersion: "1",
            version: "1",
          },
        ],
      }],
      [/^\/api\/presets\/github-issue-breakdown-implement$/, {
        slug: "github-issue-breakdown-implement",
        title: "GitHub Issue Breakdown and Implement",
        description: "Create dependent GitHub issue workflows.",
        latestVersion: "1",
        version: "1",
        inputs: [],
      }],
      [/^\/api\/presets\/github-issue-breakdown-implement:expand$/, () => ({
        steps: [
          {
            id: "tpl:github-issue-breakdown-implement:1:01",
            title: "Create GitHub issue workflows",
            instructions: "Create one implementation workflow per issue.",
            skill: {
              id: "story.create_github_issue_implement_workflows",
              args: {},
            },
            githubOrchestration,
          },
        ],
        appliedTemplate: {
          slug: "github-issue-breakdown-implement",
          version: "1",
        },
        capabilities: ["git", "gh"],
        warnings: [],
      })],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Break down the GitHub issue and implement each story." },
    });
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(presetSelect.options).some(
          (option) =>
            option.value === "github-issue-breakdown-implement",
        ),
      ).toBe(true);
    });
    fireEvent.change(presetSelect, {
      target: { value: "github-issue-breakdown-implement" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest();
    const payload = request.payload as Record<string, unknown>;
    const task = payload.task as Record<string, unknown>;
    expect(
      (task.steps as Array<Record<string, unknown>>)[0]
        ?.githubOrchestration,
    ).toEqual(githubOrchestration);
  });

  it("does not force none publish mode from stale Jira Breakdown preset provenance", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, {
        items: [
          {
            slug: "jira-breakdown-orchestrate",
            title: "Jira Breakdown and Orchestrate",
            description: "Create dependent Jira Orchestrate tasks.",
            latestVersion: "1",
            version: "1",
            workflowPublish: { mode: "none" },
          },
        ],
      }],
      [/^\/api\/presets\/jira-breakdown-orchestrate$/, {
        slug: "jira-breakdown-orchestrate",
        title: "Jira Breakdown and Orchestrate",
        description: "Create dependent Jira Orchestrate tasks.",
        latestVersion: "1",
        version: "1",
        inputs: [
          {
            name: "feature_request",
            label: "Declarative Design Path or Text",
            type: "markdown",
            required: true,
          },
        ],
      }],
      [/^\/api\/presets\/jira-breakdown-orchestrate:expand$/, {
        steps: [
          {
            id: "tpl:jira-breakdown-orchestrate:1:01",
            title: "Break down preferred source input",
            instructions: "Break down the feature request.",
            skill: { id: "moonspec-breakdown", args: {} },
          },
          {
            id: "tpl:jira-breakdown-orchestrate:1:02",
            title: "Create Jira stories",
            instructions: "Create Jira stories.",
            skill: { id: "story.create_jira_issues", args: {} },
          },
          {
            id: "tpl:jira-breakdown-orchestrate:1:03",
            title: "Create dependent Jira Orchestrate tasks",
            instructions: "Create one Jira Orchestrate task per story.",
            skill: { id: "story.create_jira_orchestrate_tasks", args: {} },
          },
        ],
        appliedTemplate: {
          slug: "jira-breakdown-orchestrate",
          version: "1",
        },
        capabilities: ["git"],
        warnings: [],
      }],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const taskPublishSelect = () =>
      screen
        .getAllByLabelText("Publish Mode")
        .find(
          (element): element is HTMLSelectElement =>
            element instanceof HTMLSelectElement &&
            element.getAttribute("name") === "publishMode",
        ) as HTMLSelectElement;

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Start from the combined preset." },
    });
    selectStepType(step, "Preset");
    const stepPresetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(stepPresetSelect.options).some(
          (option) =>
            option.text === "Jira Breakdown and Orchestrate",
        ),
      ).toBe(true);
    });
    fireEvent.change(stepPresetSelect, {
      target: { value: "jira-breakdown-orchestrate" },
    });
    await waitFor(() => {
      expect(taskPublishSelect().value).toBe("none");
    });

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    expect(
      await screen.findByDisplayValue("Break down the feature request."),
    ).toBeTruthy();

    while (screen.getAllByRole("button", { name: "Remove step" }).length > 1) {
      fireEvent.click(
        screen.getAllByRole("button", { name: "Remove step" }).at(-1)!,
      );
    }
    const remainingStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(remainingStep).getByLabelText("Instructions"), {
      target: { value: "Implement this as a normal PR-publishing task." },
    });

    await waitFor(() => {
      expect(taskPublishSelect().disabled).toBe(false);
    });
    fireEvent.change(taskPublishSelect(), {
      target: { value: "pr_with_merge_automation" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest();
    const payload = request.payload as Record<string, unknown>;
    const task = payload.task as Record<string, unknown>;
    expect(payload.publishMode).toBe("pr");
    expect(payload.mergeAutomation).toEqual({ enabled: true });
    expect(task.publish).toEqual({ mode: "pr" });
    expect(task).not.toHaveProperty("appliedStepTemplates");
  });

  it("expands generated preset steps into editable executable steps", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const presetManagementSection = await screen.findByLabelText(
      "Preset Management",
    );
    expect(
      within(presetManagementSection).queryByRole("button", { name: "Apply" }),
    ).toBeNull();

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Keep authored MM-578 preset placeholder." },
    });
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "mm-578-preset" },
    });

    expect(
      screen.getByDisplayValue("Keep authored MM-578 preset placeholder."),
    ).toBeTruthy();
    expect(screen.queryByDisplayValue("Fetch MM-578.")).toBeNull();

    const expandButton = within(step).getByRole("button", { name: "Expand" });
    expect(expandButton.classList.contains("secondary")).toBe(false);
    fireEvent.click(expandButton);

    expect(await screen.findByDisplayValue("Fetch MM-578.")).toBeTruthy();
    expect(screen.getByDisplayValue("Implement MM-578.")).toBeTruthy();
    expect(
      screen.getByText((content) =>
        content.includes("Generated steps should be reviewed before apply."),
      ),
    ).toBeTruthy();
    expect(screen.queryByLabelText("Step Preset")).toBeNull();

    const firstGeneratedStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(firstGeneratedStep).getByLabelText("Step 1 Instructions"), {
      target: { value: "Edited generated MM-578 step." },
    });
    expect(screen.getByDisplayValue("Edited generated MM-578 step.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const submittedStep = latestCreateTaskSteps()[0];
    if (!submittedStep) {
      throw new Error("Expected submitted first step");
    }
    expect(submittedStep.instructions).toBe("Edited generated MM-578 step.");
    expect(submittedStep.repositoryOperation).toBeUndefined();
    expect(submittedStep.source).toMatchObject({
      kind: "detached",
      presetId: "mm-578-preset",
      includePath: ["root", "fetch"],
      originalStepId: "fetch-jira-issue",
    });
  });

  it("clears generated repository authority when the step type changes", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "mm-578-preset" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    expect(await screen.findByDisplayValue("Fetch MM-578.")).toBeTruthy();

    const generatedStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(generatedStep, "Skill");
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expect(latestCreateTaskSteps()[0]?.repositoryOperation).toBeUndefined();
  });

  it("submits applied preset-generated Tool and Skill steps with executable binding and provenance", async () => {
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
      target: { value: "mm-578-preset" },
    });

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    expect(await screen.findByDisplayValue("Fetch MM-578.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        task: {
          steps: Array<Record<string, unknown>>;
          authoredPresets?: Array<Record<string, unknown>>;
          appliedStepTemplates?: Array<Record<string, unknown>>;
        };
      };
    };
    expect(request.payload.task.steps[0]).toEqual({
      id: "tpl:mm-578-preset:1:01",
      title: "Fetch Jira issue",
      type: "tool",
      repositoryOperation: "read",
      instructions: "Fetch MM-578.",
      tool: {
        type: "tool",
        id: "jira.get_issue",
        inputs: { issueKey: "MM-578" },
      },
      source: {
        kind: "preset-derived",
        presetId: "mm-578-preset",
        presetDigest: "digest-1",
        includePath: ["root", "fetch"],
        originalStepId: "fetch-jira-issue",
      },
    });
    expect(request.payload.task.steps[0]?.["skill"]).toBeUndefined();
    expect(request.payload.task.steps[1]).toEqual({
      id: "tpl:mm-578-preset:1:02",
      title: "Implement preset story",
      type: "skill",
      repositoryOperation: "write",
      instructions: "Implement MM-578.",
      annotations: {
        issueImplementRole: "moonspec-remediation-loop",
        remediationLoop: {
          hardMaxAttempts: 6,
          remediationTool: { selectedSkill: "remediate-issue" },
          verificationTool: { selectedSkill: "moonspec-verify" },
        },
      },
      skill: {
        id: "moonspec-orchestrate",
        args: { issueKey: "MM-578" },
      },
      source: {
        kind: "preset-derived",
        presetId: "mm-578-preset",
        presetDigest: "digest-1",
        includePath: ["root", "implement"],
        originalStepId: "implement-preset-story",
      },
    });
    expect(request.payload.task.steps[1]?.["tool"]).toBeUndefined();
    expect(request.payload.task.authoredPresets).toEqual([
      {
        presetSlug: "mm-578-preset",
        presetDigest: "digest-1",
        includePath: ["mm-578-preset"],
      },
    ]);
    expect(request.payload.task.appliedStepTemplates?.[0]).toMatchObject({
      slug: "mm-578-preset",
      composition: {
        slug: "mm-578-preset",
        stepIds: [
          "tpl:mm-578-preset:1:01",
          "tpl:mm-578-preset:1:02",
        ],
      },
      authoredPresets: [
        {
          presetSlug: "mm-578-preset",
          presetDigest: "digest-1",
        },
      ],
    });
  });

  it("preserves remediation-loop annotations in artifact-backed preset submissions", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/artifacts") {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            artifact_ref: { artifact_id: "art-remediation-loop" },
            upload: {
              mode: "single_put",
              upload_url: "/api/artifacts/art-remediation-loop/content",
            },
          }),
        } as Response);
      }
      if (url === "/api/artifacts/art-remediation-loop/content") {
        return Promise.resolve({ ok: true, text: async () => "" } as Response);
      }
      if (url === "/api/artifacts/art-remediation-loop/complete") {
        return Promise.resolve({
          ok: true,
          json: async () => ({ artifact_id: "art-remediation-loop" }),
        } as Response);
      }
      if (url === "/api/artifacts/art-remediation-loop/links") {
        return Promise.resolve({
          ok: true,
          json: async () => ({ artifact_id: "art-remediation-loop" }),
        } as Response);
      }
      return mockMm578PresetFetch(input);
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "mm-578-preset" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    const remediationInstructions = await screen.findByDisplayValue(
      "Implement MM-578.",
    );

    fireEvent.change(remediationInstructions, {
      target: { value: "Continue remediation work. ".repeat(400) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/artifacts/art-remediation-loop/content",
        expect.objectContaining({ method: "PUT" }),
      );
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const uploadCall = fetchSpy.mock.calls
      .filter(
        ([url]) =>
          String(url) === "/api/artifacts/art-remediation-loop/content",
      )
      .at(-1);
    const artifactInput = JSON.parse(String(uploadCall?.[1]?.body || "{}")) as {
      workflow?: { steps?: Array<Record<string, unknown>> };
    };
    expect(artifactInput.workflow?.steps?.[1]?.annotations).toEqual({
      issueImplementRole: "moonspec-remediation-loop",
      remediationLoop: {
        hardMaxAttempts: 6,
        remediationTool: { selectedSkill: "remediate-issue" },
        verificationTool: { selectedSkill: "moonspec-verify" },
      },
    });
  });

  it("auto-expands an unresolved Preset during Create submit without mutating the visible draft", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Keep unresolved MM-578 preset placeholder." },
    });
    await chooseMm578Preset(step);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const steps = latestCreateTaskSteps();
    expect(steps).toHaveLength(2);
    expect(steps.map((entry) => entry.type)).toEqual(["tool", "skill"]);
    expect(steps.map((entry) => entry.repositoryOperation)).toEqual([
      "read",
      "write",
    ]);
    expect(steps.some((entry) => entry.type === "preset")).toBe(false);
    expect(steps[0]?.source).toEqual({
      kind: "preset-derived",
      presetId: "mm-578-preset",
      presetDigest: "digest-1",
      includePath: ["root", "fetch"],
      originalStepId: "fetch-jira-issue",
    });
    expect(
      (
        latestCreateRequest() as {
          payload?: {
            task?: {
              authoredPresets?: Array<Record<string, unknown>>;
              skills?: Record<string, unknown>;
            };
          };
        }
      ).payload?.task?.authoredPresets,
    ).toEqual([
      {
        presetSlug: "mm-578-preset",
        presetDigest: "digest-1",
        includePath: ["mm-578-preset"],
      },
    ]);
    expect(
      (
        latestCreateRequest() as {
          payload?: { task?: { skills?: Record<string, unknown> } };
        }
      ).payload?.task?.skills,
    ).toBeUndefined();
    expect(
      screen.getByDisplayValue("Keep unresolved MM-578 preset placeholder."),
    ).toBeTruthy();
    expect(screen.queryByDisplayValue("Fetch MM-578.")).toBeNull();
    expect(
      (
        latestCreateRequest() as {
          payload?: { requiredCapabilities?: string[] };
        }
      ).payload?.requiredCapabilities,
    ).toContain("jira");
  });

  it("auto-expands multiple unresolved Presets in authored step order", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const firstStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(firstStep);
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const secondStep = (await screen.findByText("Step 2")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(secondStep);
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const thirdStep = (await screen.findByText("Step 3")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(thirdStep);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expect(
      fetchSpy.mock.calls.filter(([url]) =>
        String(url).startsWith(
          "/api/presets/mm-578-preset:expand",
        ),
      ),
    ).toHaveLength(3);
    expect(
      latestCreateTaskSteps().map((entry) => [
        entry.id,
        entry.type,
        (entry.source as Record<string, unknown> | undefined)
          ?.originalStepId,
      ]),
    ).toEqual([
      ["tpl:mm-578-preset:1:01", "tool", "fetch-jira-issue"],
      ["tpl:mm-578-preset:1:02", "skill", "implement-preset-story"],
      ["tpl:mm-578-preset:1:01", "tool", "fetch-jira-issue"],
      ["tpl:mm-578-preset:1:02", "skill", "implement-preset-story"],
      ["tpl:mm-578-preset:1:01", "tool", "fetch-jira-issue"],
      ["tpl:mm-578-preset:1:02", "skill", "implement-preset-story"],
    ]);
  });

  it("continues expanding the next Preset when a prior Preset expands to zero steps", async () => {
    let expansionCount = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (
        (url === "/api/presets/mm-578-preset:expand")
      ) {
        expansionCount += 1;
        if (expansionCount === 1) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              steps: [],
              appliedTemplate: {
                slug: "mm-578-preset",
                version: "1",
              },
              warnings: [],
            }),
          } as Response);
        }
      }
      return mockMm578PresetFetch(input);
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const firstStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(firstStep);
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const secondStep = (await screen.findByText("Step 2")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(secondStep);

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expect(expansionCount).toBe(2);
    expect(latestCreateTaskSteps().map((entry) => entry.type)).toEqual([
      "tool",
      "skill",
    ]);
  });

  it("guards duplicate non-Preset submit clicks while final submission is in progress", async () => {
    const createResolvers: Array<(response: Response) => void> = [];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/executions$/, () => new Promise<Response>((resolve) => {
        createResolvers.push(resolve);
      })],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Create a regular task." },
    });
    const createButton = screen.getByRole("button", { name: "Start Workflow" });
    fireEvent.click(createButton);
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(createResolvers).toHaveLength(1);
    });
    const completeCreate = createResolvers[0];
    if (!completeCreate) {
      throw new Error("Create promise was not captured.");
    }
    completeCreate({
      ok: true,
      json: async () => ({ workflowId: "mm:workflow-regular" }),
    } as Response);

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.filter(([url]) => String(url) === "/api/executions"),
      ).toHaveLength(1);
    });
  });

  it("requires explicit reselection for a retained scoped preset key instead of substituting a same-slug preset", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await fallback(input, init);
      if (String(input) === "/api/executions/mm%3Aauto-preset-edit?source=temporal") {
        const data = await response.json();
        data.inputParameters.workflow.steps[0].preset.id = "personal::legacy-owner::mm-578-preset";
        return { ...response, json: async () => data } as Response;
      }
      return response;
    });
    window.history.pushState({}, "Task Edit", "/workflows/new?rerunExecutionId=mm%3Aauto-preset-edit&mode=edit");
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    expect(await screen.findByRole("heading", { name: "Edit Workflow" })).toBeTruthy();
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    await waitFor(() => expect(getStepTypeRadio(step, "Preset").checked).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));
    await waitFor(() => expect(screen.getAllByText("This preset is no longer available. Choose a current preset before continuing.").length).toBeGreaterThan(0));
    expect(fetchSpy.mock.calls.some(([url]) => String(url).includes(":expand"))).toBe(false);
    expect(fetchSpy.mock.calls.some(([url]) => String(url).endsWith("/update"))).toBe(false);
  });

  it("uses the same submit-time expansion path for edited reruns", async () => {
    window.history.pushState(
      {},
      "Task Edit",
      "/workflows/new?rerunExecutionId=mm%3Aauto-preset-edit&mode=edit",
    );
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    expect(await screen.findByRole("heading", { name: "Edit Workflow" })).toBeTruthy();
    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await waitFor(() => {
      expect(getStepTypeRadio(step, "Preset").checked).toBe(true);
      expect(
        (within(step).getByLabelText("Preset Template") as HTMLSelectElement)
          .value,
      ).toBe("mm-578-preset");
    });

    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions/mm%3Aauto-preset-edit/update",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const updateCall = fetchSpy.mock.calls
      .filter(
        ([url]) => String(url) === "/api/executions/mm%3Aauto-preset-edit/update",
      )
      .at(-1);
    const request = JSON.parse(String(updateCall?.[1]?.body || "{}")) as {
      updateName?: string;
      parametersPatch?: {
        task?: unknown;
        workflow?: { steps?: Array<Record<string, unknown>> };
      };
    };
    expect(request.updateName).toBe("RequestRerun");
    expect(request.parametersPatch?.task).toBeUndefined();
    expect(request.parametersPatch?.workflow?.steps?.map((entry) => entry.type)).toEqual([
      "tool",
      "skill",
    ]);
    expect(
      request.parametersPatch?.workflow?.steps?.some(
        (entry) => entry.type === "preset",
      ),
    ).toBe(false);
  });

  it("sends canonical edited-rerun patches without dropping expanded preset steps", async () => {
    window.history.pushState(
      {},
      "Task Edit",
      "/workflows/new?rerunExecutionId=mm%3Acanonical-preset-edit&mode=edit",
    );
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    expect(await screen.findByRole("heading", { name: "Edit Workflow" })).toBeTruthy();
    const firstStep = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    expect(await screen.findByText("Step 2")).toBeTruthy();
    expect(await screen.findByDisplayValue("Implement MM-901.")).toBeTruthy();

    fireEvent.change(within(firstStep).getByLabelText("Step 1 Instructions"), {
      target: { value: "Fetch edited MM-901." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions/mm%3Acanonical-preset-edit/update",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const updateCall = fetchSpy.mock.calls
      .filter(
        ([url]) =>
          String(url) === "/api/executions/mm%3Acanonical-preset-edit/update",
      )
      .at(-1);
    const request = JSON.parse(String(updateCall?.[1]?.body || "{}")) as {
      updateName?: string;
      parametersPatch?: {
        task?: unknown;
        workflow?: {
          appliedStepTemplates?: Array<Record<string, unknown>>;
          steps?: Array<Record<string, unknown>>;
        };
      };
    };
    expect(request.updateName).toBe("RequestRerun");
    expect(request.parametersPatch?.task).toBeUndefined();
    expect(
      request.parametersPatch?.workflow?.steps?.map((entry) => entry.title),
    ).toEqual(["Fetch Jira issue", "Implement preset story"]);
    expect(request.parametersPatch?.workflow?.steps?.[0]?.instructions).toBe(
      "Fetch edited MM-901.",
    );
    expect(
      request.parametersPatch?.workflow?.appliedStepTemplates?.[0]?.slug,
    ).toBe("jira-implement");
  });

  it("does not auto-expand or submit on non-submit Preset interactions", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(step);

    expect(
      fetchSpy.mock.calls.some(([url]) =>
        String(url).startsWith(
          "/api/presets/mm-578-preset:expand",
        ),
      ),
    ).toBe(false);
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("blocks submit-time expansion warnings that require manual review", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets\/mm-578-preset:expand$/, {
        steps: [
          {
            id: "tpl:mm-578-preset:1:01",
            title: "Fetch Jira issue",
            instructions: "Fetch MM-578.",
            tool: {
              type: "tool",
              id: "jira.get_issue",
              inputs: { issueKey: "MM-578" },
            },
          },
        ],
        warnings: ["Requires manual review before submission."],
      }],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(step);
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      (
        await screen.findAllByText(
          "Failed to expand preset: Requires manual review before submission.",
        )
      ).length,
    ).toBeGreaterThan(0);
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("blocks ambiguous Preset-step attachment retargeting during submit-time expansion", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(step);
    const file = new File(["image"], "evidence.png", { type: "image/png" });
    fireEvent.change(within(step).getByLabelText("Step 1 attachment file picker"), {
      target: { files: [file] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      (
        await screen.findAllByText(
          "Failed to expand preset: Preset attachment retargeting requires manual review before submission.",
        )
      ).length,
    ).toBeGreaterThan(0);
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });

  it("guards duplicate submit clicks while auto-expansion is in progress", async () => {
    const expansionResolvers: Array<(response: Response) => void> = [];
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets\/mm-578-preset:expand$/, () => new Promise<Response>((resolve) => {
        expansionResolvers.push(resolve);
      })],
    ], (_url, _init, input) => mockMm578PresetFetch(input)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    await chooseMm578Preset(step);
    const createButton = screen.getByRole("button", { name: "Start Workflow" });
    fireEvent.click(createButton);
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(expansionResolvers).toHaveLength(1);
    });
    expect(
      fetchSpy.mock.calls.filter(([url]) =>
        String(url).startsWith(
          "/api/presets/mm-578-preset:expand",
        ),
      ),
    ).toHaveLength(1);
    const completeExpansion = expansionResolvers[0];
    if (!completeExpansion) {
      throw new Error("Expansion promise was not captured.");
    }
    completeExpansion({
      ok: true,
      json: async () => ({
        steps: [
          {
            id: "tpl:mm-578-preset:1:01",
            title: "Fetch Jira issue",
            instructions: "Fetch MM-578.",
            tool: {
              type: "tool",
              id: "jira.get_issue",
              inputs: { issueKey: "MM-578" },
            },
          },
        ],
        appliedTemplate: {
          slug: "mm-578-preset",
          version: "1",
        },
      }),
    } as Response);

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    expect(
      fetchSpy.mock.calls.filter(([url]) => String(url) === "/api/executions"),
    ).toHaveLength(1);
  });

  it("keeps drafts unchanged on expansion failure and blocks unresolved Preset submission", async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (
        (url === "/api/presets/mm-578-preset:expand")
      ) {
        return Promise.resolve({
          ok: false,
          text: async () => "Generated step validation failed.",
        } as Response);
      }
      return mockMm578PresetFetch(input);
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Keep authored MM-578 preset step." },
    });
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "mm-578-preset" },
    });

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    expect(
      await within(step).findByText(
        "Failed to expand preset: Generated step validation failed.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByDisplayValue("Keep authored MM-578 preset step."),
    ).toBeTruthy();
    expect(screen.queryByDisplayValue("Fetch MM-578.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect(
      (
        await screen.findAllByText(
          "Failed to expand preset: Generated step validation failed.",
        )
      ).length,
    ).toBeGreaterThan(0);
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
    ).toBe(false);
  });
});

describe("Task Create schema-driven capability inputs", () => {
  // A batch parent whose child publish default follows the selected run: a
  // read-only verification cohort publishes nothing, an implementation cohort
  // publishes a PR.
  const batchSchemaPresetContract = {
    inputSchema: {
      type: "object",
      required: ["run_ref"],
      properties: {
        run_ref: {
          type: "string",
          title: "Run",
          enum: ["skill:verify", "preset:implement"],
        },
        publish_mode: {
          type: "string",
          title: "Publish override",
          enum: ["none", "branch", "pr"],
        },
        run_label: { type: "string", title: "Run label" },
        branch_prefix: { type: "string", title: "Branch prefix" },
      },
    },
    uiSchema: {
      run_ref: { widget: "select" },
      publish_mode: {
        widget: "select",
        advanced: true,
        defaultFrom: {
          field: "run_ref",
          map: { "skill:verify": "none", "preset:implement": "pr" },
        },
      },
      // A free-text source: the operator can type any value, including one that
      // names an inherited `Object.prototype` member.
      branch_prefix: {
        defaultFrom: {
          field: "run_label",
          map: { verify: "verify/", implement: "implement/" },
        },
      },
    },
    defaults: {
      run_ref: "skill:verify",
      publish_mode: "none",
      run_label: "",
      branch_prefix: "",
    },
  };
  let fetchSpy: MockInstance;

  function mockSchemaCapabilityFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
    const url = String(input);
    if (url.startsWith("/api/workflows/skills")) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          items: {
            worker: [
              "schema.skill",
              "schema.other",
              "no-schema.skill",
              "pr-resolver",
            ],
          },
          legacyItems: [
            {
              id: "schema.skill",
              description: "Schema-backed Skill fixture.",
              contractDigest: "sha256:current-skill-contract",
              contentDigest: "sha256:current-skill-content",
              contentRef: "artifact://skill/schema.skill",
              inputSchema: {
                type: "object",
                required: ["repository"],
                properties: {
                  repository: {
                    type: "string",
                    title: "Repository name",
                    "x-moonmind-widget": "repository",
                  },
                  branch: {
                    type: "string",
                    title: "Branch",
                    "x-moonmind-widget": "branch",
                  },
                  notes: {
                    type: "string",
                    title: "Notes",
                    "x-moonmind-widget": "textarea",
                  },
                  markdown: {
                    type: "string",
                    title: "Markdown",
                    "x-moonmind-widget": "markdown",
                  },
                  effort: { type: "number", title: "Effort" },
                  enabled: { type: "boolean", title: "Enabled" },
                  priority: {
                    type: "string",
                    title: "Priority",
                    enum: ["low", "high"],
                  },
                  labels: {
                    type: "array",
                    title: "Labels",
                    items: {
                      type: "string",
                      enum: ["frontend", "backend"],
                    },
                  },
                  homepage: {
                    type: "string",
                    format: "uri",
                    title: "Homepage",
                  },
                  email: {
                    type: "string",
                    format: "email",
                    title: "Email",
                  },
                  due: {
                    type: "string",
                    format: "date",
                    title: "Due",
                  },
                  starts_at: {
                    type: "string",
                    format: "date-time",
                    title: "Starts at",
                  },
                  metadata: { type: "object", title: "Metadata" },
                  json_metadata: {
                    type: "object",
                    title: "JSON metadata",
                    "x-moonmind-widget": "json",
                  },
                  unsupported_widget: {
                    type: "string",
                    title: "Unsupported widget",
                    "x-moonmind-widget": "external.lookup",
                  },
                },
              },
              uiSchema: {},
              defaults: {
                repository: "MoonLadderStudios/MoonMind",
                branch: "main",
                effort: 2,
                enabled: true,
                priority: "high",
                labels: ["frontend"],
                metadata: { source: "skill" },
              },
            },
            {
              id: "schema.other",
              inputSchema: {
                type: "object",
                required: ["repository"],
                properties: {
                  repository: {
                    type: "string",
                    title: "Repository name",
                    "x-moonmind-widget": "repository",
                  },
                  branch: {
                    type: "string",
                    title: "Branch",
                    "x-moonmind-widget": "branch",
                  },
                },
              },
              uiSchema: {},
              defaults: {
                repository: "MoonLadderStudios/Other",
                branch: "develop",
              },
            },
            {
              id: "no-schema.skill",
              description: "Instruction-driven Skill fixture.",
              inputSchema: {},
              uiSchema: {},
              defaults: {},
            },
            {
              id: "pr-resolver",
              description: "Resolve a pull request.",
              inputSchema: {
                type: "object",
                properties: {
                  pr: {
                    type: "string",
                    title: "Pull request",
                    description:
                      "PR number or PR URL. MoonMind requires either this value or a head branch so the resolver cannot target the wrong PR.",
                  },
                  branch: {
                    type: "string",
                    title: "Head branch",
                    description:
                      "PR head branch. MoonMind requires either this value or a PR number or URL so the resolver cannot target the wrong PR.",
                  },
                },
                anyOf: [{ required: ["pr"] }, { required: ["branch"] }],
              },
              uiSchema: {},
              defaults: {},
            },
          ],
        }),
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
    if (url === "/api/presets") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          items: [
            {
              slug: "jira-schema-preset",
              title: "Jira Schema Preset",
              description: "Schema-driven Jira preset.",
              latestVersion: "1",
              version: "1",
              inputSchema: {
                type: "object",
                required: ["jira_issue"],
                properties: {
                  jira_issue: {
                    type: "object",
                    title: "Jira issue",
                    required: ["key"],
                    properties: {
                      key: { type: "string", title: "Issue key" },
                      summary: { type: "string", title: "Summary" },
                    },
                  },
                },
              },
              uiSchema: {
                jira_issue: {
                  widget: "jira.issue-picker",
                  allowManualKeyEntry: true,
                  searchPlaceholder: "Search Jira issues",
                },
              },
              defaults: {},
            },
            {
              slug: "github-schema-preset",
              title: "GitHub Schema Preset",
              description: "Schema-driven GitHub preset.",
              latestVersion: "1",
              version: "1",
              inputSchema: {
                type: "object",
                required: ["github_issue"],
                properties: {
                  github_issue: {
                    type: "object",
                    title: "GitHub issue",
                    required: ["repository", "number"],
                    properties: {
                      repository: { type: "string", title: "Repository" },
                      number: { type: "integer", title: "Issue number" },
                      title: { type: "string" },
                      body: { type: "string" },
                      url: { type: "string", format: "uri" },
                      state: { type: "string" },
                      labels: { type: "array", items: { type: "string" } },
                    },
                  },
                },
              },
              uiSchema: {
                github_issue: {
                  widget: "github.issue-picker",
                  allowManualIssueEntry: true,
                  searchPlaceholder: "Search GitHub issues",
                },
              },
              defaults: {},
            },
            {
              slug: "batch-schema-preset",
              title: "Batch Schema Preset",
              description: "Schema-driven batch preset.",
              latestVersion: "1",
              version: "1",
              ...batchSchemaPresetContract,
            },
            {
              slug: "generic-schema-preset",
              title: "Generic Schema Preset",
              description: "Schema-driven generic preset.",
              latestVersion: "1",
              version: "1",
              inputSchema: {
                type: "object",
                required: ["summary", "urgent"],
                properties: {
                  summary: { type: "string", title: "Summary" },
                  urgent: { type: "boolean", title: "Urgent" },
                  estimate: { type: "number", title: "Estimate" },
                  priority: {
                    type: "string",
                    title: "Priority",
                    enum: ["low", "high"],
                  },
                  labels: {
                    type: "array",
                    title: "Labels",
                    description: "JSON array of labels",
                    items: { type: "string" },
                  },
                  metadata: { type: "object", title: "Metadata" },
                  assignee_email: {
                    type: "string",
                    format: "email",
                    title: "Assignee email",
                  },
                  mode: {
                    title: "Mode",
                    oneOf: [
                      { const: "draft", title: "Draft" },
                      { const: "submit", title: "Submit" },
                    ],
                  },
                  unsupported_widget: {
                    type: "string",
                    title: "Unsupported widget",
                    "x-moonmind-widget": "external.lookup",
                  },
                  unsafe_default: {
                    type: "string",
                    title: "Unsafe default",
                  },
                },
              },
              uiSchema: {},
              defaults: {
                summary: "Default summary",
                urgent: false,
                estimate: 3,
                priority: "high",
                labels: ["schema"],
                metadata: { source: "fixture" },
                assignee_email: "team@example.com",
                mode: "draft",
                unsafe_default: "token=raw-secret",
              },
            },
            {
              slug: "github-search-scope-schema-preset",
              title: "GitHub Search Scope Preset",
              description: "Schema-driven GitHub issue search preset.",
              latestVersion: "1",
              version: "1",
              inputSchema: {
                type: "object",
                required: [],
                properties: {
                  issue_search: { type: "string", title: "GitHub Issue Search" },
                  include_all_authors: {
                    type: "boolean",
                    title: "Include issues created by other users",
                    description:
                      "By default, only issues created by the GitHub account used for this search are eligible.",
                    default: false,
                  },
                },
              },
              uiSchema: {
                issue_search: {
                  widget: "text",
                  searchPlaceholder: "Search GitHub issues",
                },
                include_all_authors: { widget: "checkbox" },
              },
              defaults: { include_all_authors: false },
            },
          ],
        }),
      } as Response);
    }
    if (url === "/api/presets/github-search-scope-schema-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "github-search-scope-schema-preset",
          title: "GitHub Search Scope Preset",
          description: "Schema-driven GitHub issue search preset.",
          latestVersion: "1",
          version: "1",
          inputSchema: {
            type: "object",
            required: [],
            properties: {
              issue_search: { type: "string", title: "GitHub Issue Search" },
              include_all_authors: {
                type: "boolean",
                title: "Include issues created by other users",
                description:
                  "By default, only issues created by the GitHub account used for this search are eligible.",
                default: false,
              },
            },
          },
          uiSchema: {
            issue_search: {
              widget: "text",
              searchPlaceholder: "Search GitHub issues",
            },
            include_all_authors: { widget: "checkbox" },
          },
          defaults: { include_all_authors: false },
        }),
      } as Response);
    }
    if (url === "/api/presets/github-search-scope-schema-preset:expand") {
      const payload = JSON.parse(String(init?.body || "{}")) as {
        inputs?: Record<string, unknown>;
      };
      return Promise.resolve({
        ok: true,
        json: async () => ({
          steps: [
            {
              id: "tpl:github-search-scope-schema-preset:1:01",
              title: "Search GitHub issues",
              instructions: "Search GitHub issues.",
              tool: { type: "tool", id: "github.load_issue_preset_brief", inputs: payload.inputs },
            },
          ],
          appliedTemplate: { slug: "github-search-scope-schema-preset", version: "1", inputs: payload.inputs },
          capabilities: ["gh"],
          warnings: [],
        }),
      } as Response);
    }
    if (url === "/api/presets/jira-schema-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "jira-schema-preset",
          title: "Jira Schema Preset",
          description: "Schema-driven Jira preset.",
          latestVersion: "1",
          version: "1",
          inputSchema: {
            type: "object",
            required: ["jira_issue"],
            properties: {
              jira_issue: {
                type: "object",
                title: "Jira issue",
                required: ["key"],
                properties: {
                  key: { type: "string", title: "Issue key" },
                  summary: { type: "string", title: "Summary" },
                },
              },
            },
          },
          uiSchema: {
            jira_issue: {
              widget: "jira.issue-picker",
              allowManualKeyEntry: true,
              searchPlaceholder: "Search Jira issues",
            },
          },
          defaults: {},
        }),
      } as Response);
    }
    if (url === "/api/presets/github-schema-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "github-schema-preset",
          title: "GitHub Schema Preset",
          description: "Schema-driven GitHub preset.",
          latestVersion: "1",
          version: "1",
          inputSchema: {
            type: "object",
            required: ["github_issue"],
            properties: {
              github_issue: {
                type: "object",
                title: "GitHub issue",
                required: ["repository", "number"],
                properties: {
                  repository: { type: "string", title: "Repository" },
                  number: { type: "integer", title: "Issue number" },
                  title: { type: "string" },
                  body: { type: "string" },
                  url: { type: "string", format: "uri" },
                  state: { type: "string" },
                  labels: { type: "array", items: { type: "string" } },
                },
              },
            },
          },
          uiSchema: {
            github_issue: {
              widget: "github.issue-picker",
              allowManualIssueEntry: true,
              searchPlaceholder: "Search GitHub issues",
            },
          },
          defaults: {},
        }),
      } as Response);
    }
    if (url === "/api/presets/batch-schema-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "batch-schema-preset",
          title: "Batch Schema Preset",
          description: "Schema-driven batch preset.",
          latestVersion: "1",
          version: "1",
          ...batchSchemaPresetContract,
        }),
      } as Response);
    }
    if (url === "/api/presets/batch-schema-preset:expand") {
      const payload = JSON.parse(String(init?.body || "{}")) as {
        inputs?: Record<string, unknown>;
      };
      return Promise.resolve({
        ok: true,
        json: async () => ({
          steps: [
            {
              id: "tpl:batch-schema-preset:1:01",
              title: "Queue child workflows",
              instructions: "Queue child workflows.",
              skill: { id: "batch-workflows", inputs: payload.inputs },
            },
          ],
          appliedTemplate: {
            slug: "batch-schema-preset",
            version: "1",
            inputs: payload.inputs,
          },
          capabilities: ["git"],
          warnings: [],
        }),
      } as Response);
    }
    if (url === "/api/presets/generic-schema-preset") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          slug: "generic-schema-preset",
          title: "Generic Schema Preset",
          description: "Schema-driven generic preset.",
          latestVersion: "1",
          version: "1",
          inputSchema: {
            type: "object",
            required: ["summary", "urgent"],
            properties: {
              summary: { type: "string", title: "Summary" },
              urgent: { type: "boolean", title: "Urgent" },
              estimate: { type: "number", title: "Estimate" },
              priority: {
                type: "string",
                title: "Priority",
                enum: ["low", "high"],
              },
              labels: {
                type: "array",
                title: "Labels",
                description: "JSON array of labels",
              },
              metadata: { type: "object", title: "Metadata" },
              assignee_email: {
                type: "string",
                format: "email",
                title: "Assignee email",
              },
              mode: {
                title: "Mode",
                oneOf: [
                  { const: "draft", title: "Draft" },
                  { const: "submit", title: "Submit" },
                ],
              },
              unsupported_widget: {
                type: "string",
                title: "Unsupported widget",
                "x-moonmind-widget": "external.lookup",
              },
              unsafe_default: {
                type: "string",
                title: "Unsafe default",
              },
            },
          },
          uiSchema: {
            urgent: { widget: "checkbox" },
          },
          defaults: {
            summary: "Default summary",
            urgent: false,
            estimate: 3,
            priority: "high",
            labels: ["schema"],
            metadata: { source: "fixture" },
            assignee_email: "team@example.com",
            mode: "draft",
            unsafe_default: "token=raw-secret",
          },
        }),
      } as Response);
    }
    if (url === "/api/presets/github-schema-preset:expand") {
      const payload = JSON.parse(String(init?.body || "{}")) as {
        inputs?: Record<string, unknown>;
      };
      return Promise.resolve({
        ok: true,
        json: async () => ({
          steps: [
            {
              id: "tpl:github-schema-preset:1:01",
              title: "Use GitHub issue",
              instructions: "Use GitHub issue.",
              tool: { type: "tool", id: "github.load_issue_preset_brief", inputs: payload.inputs },
            },
          ],
          appliedTemplate: { slug: "github-schema-preset", version: "1", inputs: payload.inputs },
          capabilities: ["gh"],
          warnings: [],
        }),
      } as Response);
    }
    if (url === "/api/presets/jira-schema-preset:expand") {
      const payload = JSON.parse(String(init?.body || "{}")) as {
        inputs?: Record<string, unknown>;
      };
      return Promise.resolve({
        ok: true,
        json: async () => ({
          steps: [
            {
              id: "tpl:jira-schema-preset:1:01",
              title: "Use Jira issue",
              instructions: `Use ${(payload.inputs?.jira_issue as { key?: string })?.key || ""}.`,
              tool: {
                type: "tool",
                id: "jira.get_issue",
                inputs: payload.inputs,
              },
            },
          ],
          appliedTemplate: {
            slug: "jira-schema-preset",
            version: "1",
            inputs: payload.inputs,
          },
          capabilities: ["jira"],
          warnings: [],
        }),
      } as Response);
    }
    if (url.startsWith("/api/v1/provider-profiles")) {
      return Promise.resolve({
        ok: true,
        json: async () => [
          {
            profile_id: "profile:codex-default",
            account_label: "Codex Default",
            is_default: true,
          },
        ],
      } as Response);
    }
    if (url.startsWith("/api/executions?")) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ items: [] }),
      } as Response);
    }
    if (url === "/api/executions") {
      return Promise.resolve({
        ok: true,
        json: async () => ({ workflowId: "mm:schema-create" }),
      } as Response);
    }
    if (url === "/api/presets/save-from-workflow") {
      return Promise.resolve({
        ok: true,
        json: async () => ({ title: "Schema Skill Preset" }),
      } as Response);
    }
    return Promise.resolve({
      ok: false,
      status: 404,
      text: async () => `Unhandled fetch ${url}`,
    } as Response);
  }

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(mockSchemaCapabilityFetch);
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function latestSchemaCreateRequest(): Record<string, unknown> {
    const executionCall = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    expect(executionCall).toBeTruthy();
    return JSON.parse(String(executionCall?.[1]?.body || "{}")) as Record<
      string,
      unknown
    >;
  }

  it.each([
    "github-issue-implement",
    "github-issue-search-and-implement",
    "jira-implement",
  ])("submits the seeded completion target through Advanced mode for %s", async (slug) => {
    const { readFileSync } = await import("node:fs");
    const { createRequire } = await import("node:module");
    const { load } = createRequire(import.meta.url)("js-yaml") as {
      load: (source: string) => Record<string, unknown>;
    };
    const seed = load(readFileSync(`api_service/data/presets/${slug}.yaml`, "utf8"));
    const detail = {
      ...seed,
      ...(seed.annotations as Record<string, unknown>),
      version: "1",
      latestVersion: "1",
    };
    fetchSpy.mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/api/presets") {
        return Promise.resolve({ ok: true, json: async () => ({ items: [detail] }) } as Response);
      }
      if (url === `/api/presets/${slug}`) {
        return Promise.resolve({ ok: true, json: async () => detail } as Response);
      }
      if (url.startsWith(`/api/presets/${slug}:expand`)) {
        // Keep the authored form in place to prove default and explicit
        // submissions across collapse/reveal without synthetic replacement steps.
        return Promise.resolve({
          ok: false,
          status: 422,
          json: async () => ({ detail: "Captured expansion inputs" }),
          text: async () => "Captured expansion inputs",
        } as Response);
      }
      return mockSchemaCapabilityFetch(input, init);
    });

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(presetSelect.options.length).toBeGreaterThan(1));
    fireEvent.change(presetSelect, { target: { value: `${slug}` } });
    await within(step).findByLabelText("Run verification");
    if (slug.startsWith("jira-")) {
      fireEvent.change(within(step).getByLabelText("Jira issue"), { target: { value: "MM-4265" } });
    } else if (slug !== "github-issue-search-and-implement") {
      fireEvent.change(within(step).getByLabelText("GitHub issue"), {
        target: { value: "https://github.com/MoonLadderStudios/MoonMind/issues/4265" },
      });
    }

    const expandInputs = () => fetchSpy.mock.calls
      .filter(([url]) => String(url).startsWith(`/api/presets/${slug}:expand`))
      .map(([, request]) => JSON.parse(String(request?.body || "{}")).inputs as Record<string, unknown>);
    expect(within(step).queryByLabelText("Completion target ref")).toBeNull();
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(expandInputs()).toHaveLength(1));
    expect(expandInputs()[0]?.completion_target_ref).toBe("");

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    const target = await within(step).findByLabelText("Completion target ref");
    fireEvent.change(target, { target: { value: "refs/heads/release/4265" } });
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(step).queryByLabelText("Completion target ref")).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect((await within(step).findByLabelText("Completion target ref") as HTMLInputElement).value)
      .toBe("refs/heads/release/4265");
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(expandInputs()).toHaveLength(2));
    expect(expandInputs()[1]?.completion_target_ref).toBe("refs/heads/release/4265");
  });

  it("keeps an advanced-only preset schema hidden without rendering its legacy fallback", async () => {
    fetchSpy.mockImplementation(async (input, init) => {
      const response = await mockSchemaCapabilityFetch(input, init);
      if (String(input) === "/api/presets") {
        const body = await response.json();
        return {
          ok: true,
          json: async () => ({
            items: body.items.map((item: { slug: string }) => item.slug !== "batch-schema-preset" ? item : {
              ...item,
              inputs: [{ name: "override", label: "Optional override", type: "text" }],
              inputSchema: {
                type: "object",
                properties: { override: { type: "string", title: "Optional override" } },
              },
              uiSchema: { override: { advanced: true } },
              defaults: {},
            }),
          }),
        } as Response;
      }
      return response;
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(presetSelect.options.length).toBeGreaterThan(1));
    fireEvent.change(presetSelect, { target: { value: "batch-schema-preset" } });
    expect(within(step).queryByLabelText("Optional override")).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(await within(step).findByLabelText("Optional override")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(within(step).queryByLabelText("Optional override")).toBeNull();
  });

  it("renders jira.issue-picker from preset schema metadata and expands safe value", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-schema-preset" },
    });

    const issueKeyInput = await within(step).findByLabelText("Jira issue");
    fireEvent.change(issueKeyInput, { target: { value: "MM-593" } });
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, request]) => {
          if (!String(url).startsWith("/api/presets/jira-schema-preset:expand")) {
            return false;
          }
          const payload = JSON.parse(String(request?.body || "{}")) as {
            inputs?: { jira_issue?: { key?: string } };
          };
          return payload.inputs?.jira_issue?.key === "MM-593";
        }),
      ).toBe(true);
    });
  });

  it("derives jira.issue-picker expansion inputs from imported-style step instructions", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-schema-preset" },
    });
    await within(step).findByLabelText("Jira issue");
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Complete Jira issue ENG-202: Build browser shell" },
    });

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, request]) => {
          if (!String(url).startsWith("/api/presets/jira-schema-preset:expand")) {
            return false;
          }
          const payload = JSON.parse(String(request?.body || "{}")) as {
            inputs?: { jira_issue?: { key?: string } };
          };
          return payload.inputs?.jira_issue?.key === "ENG-202";
        }),
      ).toBe(true);
    });
  });



  async function selectBatchSchemaPreset(): Promise<HTMLElement> {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText(
      "Preset Template",
    ) as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "batch-schema-preset" },
    });
    await within(step).findByLabelText("Run");
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    return step;
  }

  function latestBatchExpandInputs(): Record<string, unknown> {
    const call = fetchSpy.mock.calls
      .filter(([url]) =>
        String(url).startsWith("/api/presets/batch-schema-preset:expand"),
      )
      .at(-1);
    expect(call).toBeTruthy();
    const payload = JSON.parse(String(call?.[1]?.body || "{}")) as {
      inputs?: Record<string, unknown>;
    };
    return payload.inputs || {};
  }

  it("derives a dependent input default from the selected run", async () => {
    const step = await selectBatchSchemaPreset();
    const publishSelect = within(step).getByLabelText(
      "Publish override",
    ) as HTMLSelectElement;
    // The default run is read-only verification, so children publish nothing.
    expect(publishSelect.value).toBe("none");

    fireEvent.change(within(step).getByLabelText("Run"), {
      target: { value: "preset:implement" },
    });

    // Switching to the implementation run must not queue children that
    // implement each target and then leave the work unpublished.
    await waitFor(() => {
      expect(
        (within(step).getByLabelText("Publish override") as HTMLSelectElement)
          .value,
      ).toBe("pr");
    });

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => {
      expect(latestBatchExpandInputs().publish_mode).toBe("pr");
    });
  });

  it("never replaces a dependent default the operator changed", async () => {
    const step = await selectBatchSchemaPreset();
    fireEvent.change(within(step).getByLabelText("Run"), {
      target: { value: "preset:implement" },
    });
    await waitFor(() => {
      expect(
        (within(step).getByLabelText("Publish override") as HTMLSelectElement)
          .value,
      ).toBe("pr");
    });

    fireEvent.change(within(step).getByLabelText("Publish override"), {
      target: { value: "branch" },
    });
    fireEvent.change(within(step).getByLabelText("Run"), {
      target: { value: "skill:verify" },
    });
    fireEvent.change(within(step).getByLabelText("Run"), {
      target: { value: "preset:implement" },
    });

    expect(
      (within(step).getByLabelText("Publish override") as HTMLSelectElement)
        .value,
    ).toBe("branch");

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => {
      expect(latestBatchExpandInputs().publish_mode).toBe("branch");
    });
  });

  it("derives a dependent default for a blank dependent target", async () => {
    const step = await selectBatchSchemaPreset();
    fireEvent.change(within(step).getByLabelText("Run label"), {
      target: { value: "implement" },
    });
    await waitFor(() => {
      expect(
        (within(step).getByLabelText("Branch prefix") as HTMLInputElement).value,
      ).toBe("implement/");
    });

    // Clearing a dependent text target stores "", which expansion treats as
    // omitted. The Create page must submit the same derived value the server
    // would resolve rather than an empty string.
    fireEvent.change(within(step).getByLabelText("Branch prefix"), {
      target: { value: "" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => {
      expect(latestBatchExpandInputs().branch_prefix).toBe("implement/");
    });
  });

  it("ignores an inherited object member named by a dependent source", async () => {
    const step = await selectBatchSchemaPreset();
    // `constructor` is not a declared map entry, so it must not resolve an
    // `Object.prototype` member that structuredClone would throw on.
    fireEvent.change(within(step).getByLabelText("Run label"), {
      target: { value: "constructor" },
    });

    const branchPrefix = within(step).getByLabelText(
      "Branch prefix",
    ) as HTMLInputElement;
    expect(branchPrefix.value).toBe("");

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => {
      expect(latestBatchExpandInputs().run_label).toBe("constructor");
    });
    expect(latestBatchExpandInputs().branch_prefix).toBe("");
  });

  it("renders github.issue-picker from schema metadata and normalizes manual issue URL", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "github-schema-preset" },
    });

    const issueInput = await within(step).findByLabelText("GitHub issue");
    fireEvent.change(issueInput, {
      target: { value: "https://github.com/MoonLadderStudios/Tactics/issues/123" },
    });
    expect((screen.getByLabelText("Repository") as HTMLInputElement).value).toBe(
      "MoonLadderStudios/Tactics",
    );
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url, request]) => {
          if (!String(url).startsWith("/api/presets/github-schema-preset:expand")) {
            return false;
          }
          const payload = JSON.parse(String(request?.body || "{}")) as {
            inputs?: { github_issue?: { repository?: string; number?: number; url?: string } };
          };
          return (
            payload.inputs?.github_issue?.repository === "MoonLadderStudios/Tactics" &&
            payload.inputs?.github_issue?.number === 123 &&
            payload.inputs?.github_issue?.url === "https://github.com/MoonLadderStudios/Tactics/issues/123"
          );
        }),
      ).toBe(true);
    });
  });

  it("blocks github.issue-picker expansion until a valid issue is entered", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "github-schema-preset" },
    });
    await within(step).findByLabelText("GitHub issue");

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    await waitFor(() => {
      expect(within(step).getAllByText("A GitHub issue is required.").length).toBeGreaterThan(0);
    });
    expect(
      fetchSpy.mock.calls.some(([url]) =>
        String(url).startsWith("/api/presets/github-schema-preset:expand"),
      ),
    ).toBe(false);
  });

  it("blocks dependent preset actions with field-addressable required errors", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "jira-schema-preset" },
    });
    await within(step).findByLabelText("Jira issue");

    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));

    await waitFor(() => {
      expect(within(step).getAllByText("A Jira issue is required.").length).toBeGreaterThan(0);
    });
    expect(
      fetchSpy.mock.calls.some(([url]) =>
        String(url).startsWith("/api/presets/jira-schema-preset:expand"),
      ),
    ).toBe(false);
  });

  it("renders a new schema preset without capability-id-specific code", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => {
      expect(presetSelect.options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "generic-schema-preset" },
    });

    expect(await within(step).findByLabelText("Summary")).toBeTruthy();
    expect(within(step).getByLabelText("Urgent")).toBeTruthy();
    expect((within(step).getByLabelText("Estimate") as HTMLInputElement).type).toBe("number");
    expect(within(step).getByLabelText("Priority")).toBeTruthy();
    expect(within(step).getByText("Labels")).toBeTruthy();
    expect(within(step).getByText("JSON array of labels")).toBeTruthy();
    expect(within(step).getByText("Metadata")).toBeTruthy();
    expect((within(step).getByLabelText("Assignee email") as HTMLInputElement).type).toBe("email");
    expect(within(step).getByLabelText("Mode")).toBeTruthy();
    const urgent = within(step).getByLabelText("Urgent") as HTMLInputElement;
    expect(urgent.type).toBe("checkbox");
    expect(urgent.checked).toBe(false);
    expect(within(urgent.closest("label") as HTMLElement).queryByText(/unavailable/)).toBeNull();
    fireEvent.click(urgent);
    expect(urgent.checked).toBe(true);
    expect(
      within(step).getByText(
        "Widget external.lookup is unavailable; using a text field.",
      ),
    ).toBeTruthy();
    expect((within(step).getByLabelText("Unsafe default") as HTMLInputElement).value).toBe("");
    expect(within(step).queryByDisplayValue("token=raw-secret")).toBeNull();
  });

  it("renders the self-author scope checkbox below the search field and submits its value", async () => {
    async function selectScopePreset(): Promise<HTMLElement> {
      renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      const step = (await screen.findByText("Step 1")).closest(
        "section",
      ) as HTMLElement;
      selectStepType(step, "Preset");
      const presetSelect = within(step).getByLabelText(
        "Preset Template",
      ) as HTMLSelectElement;
      await waitFor(() => {
        expect(presetSelect.options.length).toBeGreaterThan(1);
      });
      fireEvent.change(presetSelect, {
        target: { value: "github-search-scope-schema-preset" },
      });
      await within(step).findByLabelText("GitHub Issue Search");
      return step;
    }

    function latestScopeExpandInputs(): Record<string, unknown> {
      const call = fetchSpy.mock.calls
        .filter(([url]) =>
          String(url).startsWith(
            "/api/presets/github-search-scope-schema-preset:expand",
          ),
        )
        .at(-1);
      expect(call).toBeTruthy();
      const payload = JSON.parse(String(call?.[1]?.body || "{}")) as {
        inputs?: Record<string, unknown>;
      };
      return payload.inputs || {};
    }

    // Unchecked by default: the generated checkbox renders immediately below
    // the search field through the shared schema renderer and submits false.
    {
      const step = await selectScopePreset();
      const searchInput = within(step).getByLabelText(
        "GitHub Issue Search",
      ) as HTMLInputElement;
      const scopeCheckbox = within(step).getByLabelText(
        "Include issues created by other users",
      ) as HTMLInputElement;
      expect(scopeCheckbox.type).toBe("checkbox");
      expect(scopeCheckbox.checked).toBe(false);
      expect(
        within(step).getByText(
          "By default, only issues created by the GitHub account used for this search are eligible.",
        ),
      ).toBeTruthy();
      expect(
        searchInput.compareDocumentPosition(scopeCheckbox) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();

      fireEvent.change(searchInput, { target: { value: "dashboard" } });
      fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
      await waitFor(() => {
        expect(latestScopeExpandInputs().include_all_authors).toBe(false);
        expect(latestScopeExpandInputs().issue_search).toBe("dashboard");
      });
    }

    // Cleanup between flows: expansion replaces the preset step, so the
    // opt-in flow starts from a fresh draft.
    cleanup();
    fetchSpy.mockClear();

    // Checking the box submits an explicit true opt-in.
    {
      const step = await selectScopePreset();
      const scopeCheckbox = within(step).getByLabelText(
        "Include issues created by other users",
      ) as HTMLInputElement;
      fireEvent.click(scopeCheckbox);
      expect(
        (
          within(step).getByLabelText(
            "Include issues created by other users",
          ) as HTMLInputElement
        ).checked,
      ).toBe(true);
      fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
      await waitFor(() => {
        expect(latestScopeExpandInputs().include_all_authors).toBe(true);
      });
    }
  });

  it("shows required Skill inputs by default and reveals optional schema fields in Advanced mode", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });

    expect(await within(step).findByLabelText("Repository name")).toBeTruthy();
    expect(within(step).queryByLabelText("Branch")).toBeNull();
    fireEvent.click(within(step).getByRole("button", { name: "Skill info for Step 1" }));
    expect(
      await within(await screen.findByRole("tooltip")).findByTestId("skill-optional-inputs-notice-0"),
    ).toBeTruthy();
    expect(
      within(screen.getByRole("tooltip")).getByTestId("skill-optional-inputs-notice-0").textContent,
    ).toContain("Advanced mode");

    fireEvent.click(screen.getByLabelText("Advanced mode"));

    expect(await within(step).findByLabelText("Branch")).toBeTruthy();
    expect(
      screen.queryByTestId("skill-optional-inputs-notice-0"),
    ).toBeNull();
    expect(within(step).getByLabelText("Notes").tagName).toBe("TEXTAREA");
    expect(within(step).getByLabelText("Markdown").tagName).toBe("TEXTAREA");
    expect((within(step).getByRole("spinbutton", { name: "Effort" }) as HTMLInputElement).type).toBe("number");
    const enabledInput = within(step).getByLabelText("Enabled") as HTMLInputElement;
    expect(enabledInput.type).toBe("checkbox");
    expect(enabledInput.checked).toBe(true);
    expect(within(step).getByLabelText("Priority")).toBeTruthy();
    expect((within(step).getByLabelText("Labels") as HTMLSelectElement).multiple).toBe(true);
    expect((within(step).getByLabelText("Homepage") as HTMLInputElement).type).toBe("url");
    expect((within(step).getByLabelText("Email") as HTMLInputElement).type).toBe("email");
    expect((within(step).getByLabelText("Due") as HTMLInputElement).type).toBe("date");
    expect((within(step).getByLabelText("Starts at") as HTMLInputElement).type).toBe("datetime-local");
    expect(within(step).getByLabelText("Metadata").tagName).toBe("TEXTAREA");
    expect(
      within(step).getByText(
        "Widget external.lookup is unavailable; using a text field.",
      ),
    ).toBeTruthy();
  });

  it.each([
    ["Pull request", "2733", "pr"],
    ["Head branch", "agent/fix-selector", "branch"],
  ])(
    "requires a pr-resolver selector and submits %s structurally",
    async (fieldLabel, selectorValue, inputKey) => {
      renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      const step = (await screen.findByText("Step 1")).closest(
        "section",
      ) as HTMLElement;
      selectStepType(step, "Skill");
      fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
        target: { value: "pr-resolver" },
      });

      const selector = await within(step).findByLabelText(fieldLabel);
      expect(await within(step).findByLabelText("Pull request")).toBeTruthy();
      expect(within(step).getByLabelText("Head branch")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

      expect(
        await within(step).findByText(
          "Pull request or Head branch is required.",
        ),
      ).toBeTruthy();
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(false);

      fireEvent.change(selector, { target: { value: selectorValue } });
      fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

      await waitFor(() => {
        expect(
          fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
        ).toBe(true);
      });
      const request = latestSchemaCreateRequest() as {
        payload: {
          task: {
            inputs?: Record<string, unknown>;
            skill?: { inputs?: Record<string, unknown> };
            tool?: { inputs?: Record<string, unknown> };
          };
        };
      };
      expect(request.payload.task.inputs?.[inputKey]).toBe(selectorValue);
      expect(request.payload.task.skill?.inputs?.[inputKey]).toBe(selectorValue);
      expect(request.payload.task.tool?.inputs?.[inputKey]).toBe(selectorValue);
    },
  );

  it("preserves MM-1056 Skill fallback values under step.skill.inputs for MM-1047 traceability", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Skill info for Step 1" }));
    expect(
      await within(await screen.findByRole("tooltip")).findByTestId("skill-optional-inputs-notice-0"),
    ).toBeTruthy();
    expect(within(step).queryByTestId("skill-schema-fallback-0")).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    fireEvent.change(await within(step).findByLabelText("Repository name"), {
      target: { value: "MoonLadderStudios/MoonMind" },
    });
    fireEvent.change(within(step).getByLabelText("Branch"), {
      target: { value: "feature/mm-1056" },
    });
    fireEvent.change(within(step).getByLabelText("Unsupported widget"), {
      target: { value: "manual fallback survives" },
    });
    fireEvent.change(within(step).getByLabelText("Metadata"), {
      target: { value: '{"sourceIssue":"MM-1047"}' },
    });
    fireEvent.change(within(step).getByLabelText("JSON metadata"), {
      target: { value: '{"review":"structured"}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: {
        task: {
          skill?: {
            inputs?: Record<string, unknown>;
            args?: Record<string, unknown>;
            inputContractDigest?: string;
            contentDigest?: string;
            contentRef?: string;
          };
        };
      };
    };
    expect(request.payload.task.skill?.inputs).toMatchObject({
      repository: "MoonLadderStudios/MoonMind",
      branch: "feature/mm-1056",
      unsupported_widget: "manual fallback survives",
      metadata: { sourceIssue: "MM-1047" },
      json_metadata: { review: "structured" },
    });
    expect(request.payload.task.skill?.inputContractDigest).toBe(
      "sha256:current-skill-contract",
    );
    expect(request.payload.task.skill?.contentDigest).toBe(
      "sha256:current-skill-content",
    );
    expect(request.payload.task.skill?.contentRef).toBe(
      "artifact://skill/schema.skill",
    );
    expect(request.payload.task.skill?.args).toBeUndefined();
  });

  it("renders schema-less skill fallback details and remains executable", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "no-schema.skill" },
    });
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Run the no-schema Skill with instructions." },
    });

    const fallbackNote = await within(step).findByTestId("skill-schema-fallback-0");
    expect(within(fallbackNote).getByText("no-schema.skill")).toBeTruthy();
    expect(within(fallbackNote).getByText(/Instruction-driven Skill fixture/)).toBeTruthy();
    expect(
      within(fallbackNote).getByText(/does not publish structured input fields/),
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: {
        task: {
          skill?: { id?: string; inputs?: Record<string, unknown> };
        };
      };
    };
    expect(request.payload.task.skill?.id).toBe("no-schema.skill");
    expect(request.payload.task.skill?.inputs).toEqual({});
  });

  it("keeps unsupported skill widgets editable and submits entered values", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/workflows\/skills/, {
        items: { worker: ["schema.skill"] },
        legacyItems: [
          {
            id: "schema.skill",
            inputSchema: {
              type: "object",
              properties: {
                externalLookup: {
                  type: "string",
                  title: "External lookup",
                },
              },
            },
            uiSchema: {
              externalLookup: {
                widget: "remote.component",
                minimum: 99,
              },
            },
            defaults: {},
          },
        ],
      }],
    ], (_url, init, input) => mockSchemaCapabilityFetch(input, init)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Skill info for Step 1" }));
    expect(
      await within(await screen.findByRole("tooltip")).findByTestId("skill-optional-inputs-notice-0"),
    ).toBeTruthy();
    expect(within(step).queryByTestId("skill-schema-fallback-0")).toBeNull();
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    const unsupported = (await waitFor(() => {
      const input = step.querySelector<HTMLInputElement>(
        '[id^="queue-capability-input-"][id$="-externalLookup"]',
      );
      expect(input).toBeTruthy();
      return input as HTMLInputElement;
    })) as HTMLInputElement;
    expect(unsupported.disabled).toBe(false);
    fireEvent.change(unsupported, { target: { value: "preserve-me" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: {
        task: {
          skill?: { inputs?: Record<string, unknown> };
        };
      };
    };
    expect(request.payload.task.skill?.inputs).toMatchObject({
      externalLookup: "preserve-me",
    });
  });

  it("offers deployment-only skills in the skill combobox", async () => {
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/workflows\/skills/, {
        items: { worker: [], deployment: ["deployment.skill"] },
        legacyItems: [
          {
            id: "deployment.skill",
            inputSchema: {
              type: "object",
              required: ["repository"],
              properties: {
                repository: { type: "string", title: "Deployment repository" },
              },
            },
            uiSchema: {},
            defaults: {},
          },
        ],
      }],
    ], (_url, init, input) => mockSchemaCapabilityFetch(input, init)));

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    const skillInput = within(step).getByRole("combobox", { name: /skill/i });
    fireEvent.pointerDown(skillInput);

    expect(await screen.findByRole("option", { name: "deployment.skill" })).toBeTruthy();
    fireEvent.change(skillInput, {
      target: { value: "deployment.skill" },
    });

    expect(await within(step).findByLabelText("Deployment repository")).toBeTruthy();
  });

  it("submits direct skill schema inputs in the skill payload", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });

    const repositoryInput = await within(step).findByLabelText("Repository name");
    fireEvent.change(repositoryInput, {
      target: { value: "MoonLadderStudios/SchemaRepo" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: {
        task: {
          tool?: { inputs?: Record<string, unknown> };
          skill?: {
            inputs?: Record<string, unknown>;
            inputContractDigest?: string;
            args?: Record<string, unknown>;
          };
        };
      };
    };
    expect(request.payload.task.tool?.inputs).toMatchObject({
      repository: "MoonLadderStudios/SchemaRepo",
    });
    expect(request.payload.task.skill?.inputs).toMatchObject({
      repository: "MoonLadderStudios/SchemaRepo",
    });
    expect(request.payload.task.skill?.inputContractDigest).toBe(
      "sha256:current-skill-contract",
    );
    expect(request.payload.task.skill?.args).toBeUndefined();
  });

  it("saves direct skill schema inputs in preset payloads", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Save schema-backed skill inputs." },
    });
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    fireEvent.change(await within(step).findByLabelText("Repository name"), {
      target: { value: "MoonLadderStudios/SavedSchemaRepo" },
    });
    fireEvent.change(within(step).getByLabelText("Branch"), {
      target: { value: "feature/saved-schema" },
    });

    const presetsSection = await screen.findByLabelText("Preset Management");
    fireEvent.click(
      within(presetsSection).getByRole("button", { name: "Save preset" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Save preset" });
    fireEvent.change(within(dialog).getByLabelText("Preset Name"), {
      target: { value: "Schema Skill Preset" },
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Confirm save preset" }),
    );

    await waitFor(() => {
      const saveCall = fetchSpy.mock.calls.find(
        ([url, init]) =>
          String(url) === "/api/presets/save-from-workflow" &&
          init?.method === "POST",
      );
      expect(saveCall).toBeTruthy();
      const body = JSON.parse(String(saveCall?.[1]?.body || "{}")) as {
        steps: Array<{
          skill?: { args?: Record<string, unknown> };
          tool?: { inputs?: Record<string, unknown> };
        }>;
      };
      expect(body.steps[0]).not.toHaveProperty("tool");
      expect(body.steps[0]?.skill?.args).toMatchObject({
        repository: "MoonLadderStudios/SavedSchemaRepo",
        branch: "feature/saved-schema",
      });
    });
  });

  it("clears direct skill schema values when switching skills", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });

    fireEvent.change(await within(step).findByLabelText("Repository name"), {
      target: { value: "MoonLadderStudios/StaleRepo" },
    });
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.other" },
    });

    await waitFor(() => {
      expect(
        (within(step).getByLabelText("Repository name") as HTMLInputElement)
          .value,
      ).toBe("MoonLadderStudios/Other");
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: {
        task: {
          skill?: { inputs?: Record<string, unknown> };
          tool?: { inputs?: Record<string, unknown> };
        };
      };
    };
    expect(request.payload.task.tool?.inputs).toMatchObject({
      repository: "MoonLadderStudios/Other",
      branch: "develop",
    });
    expect(request.payload.task.skill?.inputs).toMatchObject({
      repository: "MoonLadderStudios/Other",
      branch: "develop",
    });
  });

  it("keeps cleared optional numeric schema inputs unset", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "schema.skill" },
    });
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    const effortInput = (await within(step).findByRole("spinbutton", { name: "Effort" })) as HTMLInputElement;
    expect(effortInput.value).toBe("2");
    fireEvent.change(effortInput, { target: { value: "" } });
    expect(effortInput.value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions"),
      ).toBe(true);
    });
    const request = latestSchemaCreateRequest() as {
      payload: { task: { tool?: { inputs?: Record<string, unknown> } } };
    };
    expect(request.payload.task.tool?.inputs?.effort).toBeUndefined();
  });
});

describe("Task Create governed Tool authoring", () => {
  let fetchSpy: MockInstance;
  let toolDiscoveryResponse: Response;
  let transitionResponse: Response;

  function latestCreateRequest(): Record<string, unknown> {
    const call = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    expect(call).toBeTruthy();
    return JSON.parse(String(call?.[1]?.body || "{}")) as Record<
      string,
      unknown
    >;
  }

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    toolDiscoveryResponse = {
      ok: true,
      json: async () => ({
        tools: [
          {
            name: "jira.get_issue",
            description: "Fetch a Jira issue.",
            inputSchema: { type: "object" },
          },
          {
            name: "jira.transition_issue",
            description: "Transition a Jira issue.",
            inputSchema: {
              type: "object",
              properties: {
                issueKey: { type: "string" },
                transitionId: { type: "string" },
              },
            },
          },
          {
            name: "github.create_pull_request",
            description: "Create a GitHub pull request.",
            inputSchema: { type: "object" },
          },
        ],
      }),
    } as Response;
    transitionResponse = {
      ok: true,
      json: async () => ({
        result: {
          transitions: [
            { id: "31", name: "In Progress", to: { name: "In Progress" } },
            { id: "51", name: "Code Review", to: { name: "Code Review" } },
          ],
        },
      }),
    } as Response;
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === "/mcp/tools") {
          return Promise.resolve(toolDiscoveryResponse);
        }
        if (url === "/mcp/tools/call") {
          return Promise.resolve(transitionResponse);
        }
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: { worker: [] } }),
          } as Response);
        }
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [], defaultBranch: "main", error: null }),
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [] }),
          } as Response);
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve({
            ok: true,
            json: async () => [
              {
                profile_id: "profile:codex-default",
                account_label: "Codex Default",
                is_default: true,
              },
            ],
          } as Response);
        }
        if (url === "/api/artifacts") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              artifact_ref: { artifact_id: "art_01ACTIVEIMAGE00000000000" },
              upload: {
                mode: "single_put",
                upload_url: "/api/artifacts/art_01ACTIVEIMAGE00000000000/content",
                required_headers: {},
              },
            }),
          } as Response);
        }
        if (url === "/api/artifacts/art_01ACTIVEIMAGE00000000000/content") {
          return Promise.resolve({ ok: true } as Response);
        }
        if (url === "/api/artifacts/art_01ACTIVEIMAGE00000000000/complete") {
          return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
        }
        if (url === "/api/artifacts/art_01ACTIVEIMAGE00000000000/links") {
          return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
        }
        if (url.startsWith("/api/executions?")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [] }),
          } as Response);
        }
        if (url === "/api/executions") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ workflowId: "mm:workflow-123" }),
          } as Response);
        }
        return Promise.resolve({
          ok: false,
          status: 404,
          text: async () => `Unhandled fetch ${url} ${String(init?.method || "GET")}`,
        } as Response);
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function optInAssessmentSetup() {
    const advanced = screen.getByLabelText('Advanced mode') as HTMLInputElement;
    const wasAdvanced = advanced.checked;
    if (!wasAdvanced) fireEvent.click(advanced);
    fireEvent.click(screen.getByRole('button', { name: 'Add assessment setup' }));
    if (!wasAdvanced) fireEvent.click(advanced);
  }

  function renderUnavailableToolDefault(noAccounts = false) {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, () => new Response(JSON.stringify(noAccounts ? [] : [{
        profile_id: "profile:codex-default", account_label: "Unavailable default", is_default: true,
        execution_selection_error: { message: "Default agent account is unavailable." },
      }]))],
    ], (_url, init, input) => originalFetch(input, init)));
    const unavailablePayload = {
      ...mockPayload,
      initialData: { dashboardConfig: {
        ...mockDashboardConfig,
        system: { ...mockDashboardConfig.system, defaultRepository: "", defaultPublishMode: "none", ...(noAccounts ? { defaultAgentRuntime: "omnigent" } : {}) },
      } },
    };
    renderWithClient(<WorkflowStartPage payload={unavailablePayload} />);
  }

  async function chooseKnownTool() {
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), { target: { value: "Fetch the issue." } });
    selectStepType(step, "Tool");
    fireEvent.click(await within(step).findByRole("button", { name: "jira.get_issue" }));
    return step;
  }

  it("submits unselected tool-only Create despite unavailable default agent", async () => {
    renderUnavailableToolDefault();
    await chooseKnownTool();
    expect(screen.queryByText(/cannot be submitted:|Settings before starting this workflow|Pick a profile, or/)).toBeNull();
    expect(document.querySelector("[data-runtime-unavailable]")).toBeNull();
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = latestCreateRequest() as { payload: { targetRuntime: string; task: { runtime: Record<string, unknown>; steps: unknown[] } } };
    expect(request.payload.task.runtime).toEqual({ mode: request.payload.targetRuntime, authored: false });
    expect(request.payload.task.steps).toEqual([expect.objectContaining({ type: "tool", tool: expect.objectContaining({ id: "jira.get_issue" }) })]);
  });

  it("submits tool-only Create without any configured LLM account", async () => {
    renderUnavailableToolDefault(true);
    await chooseKnownTool();
    expect(screen.queryByText(/cannot be submitted:|Settings before starting this workflow|Pick a profile, or/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = latestCreateRequest() as { payload: { targetRuntime: string; task: { runtime: Record<string, unknown> } } };
    expect(request.payload.task.runtime).toEqual({ mode: request.payload.targetRuntime, authored: false });
    expect(request.payload).not.toHaveProperty("agentProfile");
    expect(request.payload).not.toHaveProperty("omnigent");
  });

  it.each(["profile", "model"])("retains explicit %s in the tool-only Create request", async (choice) => {
    renderWithClient(<WorkflowStartPage payload={{ ...mockPayload, initialData: { dashboardConfig: {
      ...mockDashboardConfig, system: { ...mockDashboardConfig.system, defaultRepository: "", defaultPublishMode: "none" },
    } } }} />);
    await chooseKnownTool();
    if (choice === "profile") {
      fireEvent.change(screen.getByLabelText("Provider Profile"), { target: { value: "profile:codex-default" } });
    } else {
      fireEvent.change(screen.getByLabelText("Workflow Model"), { target: { value: "explicit-model" } });
    }
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = latestCreateRequest() as { payload: { task: { runtime: Record<string, unknown> } } };
    expect(request.payload.task.runtime).toMatchObject({ mode: "codex_cli", profileId: "profile:codex-default" });
    expect(request.payload.task.runtime).not.toHaveProperty("authored");
    if (choice === "model") expect(request.payload.task.runtime.model).toBe("explicit-model");
  });

  it.each(["profile", "model", "harness", "step model", "publishing", "mixed", "unknown tool"])(
    "preserves tool-only Create agent admission for %s intent", async (choice) => {
      renderUnavailableToolDefault();
      await chooseKnownTool();
      const start = screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement;
      expect(start.disabled).toBe(false);
      if (choice === "profile") {
        fireEvent.change(screen.getByLabelText("Provider Profile"), { target: { value: "profile:codex-default" } });
      } else if (choice === "harness") {
        fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "codex_cli" } });
      } else if (choice === "publishing") {
        fireEvent.change(screen.getByLabelText("Publish Mode"), { target: { value: "pr" } });
      } else if (choice === "mixed") {
        fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
      } else if (choice === "unknown tool") {
        fireEvent.change(screen.getByLabelText("Tool ID"), { target: { value: "unknown.operation" } });
      } else {
        fireEvent.click(screen.getByLabelText("Advanced mode"));
        fireEvent.change(screen.getByLabelText(choice === "model" ? "Workflow Model" : "Step 1 Model"), { target: { value: "explicit-model" } });
      }
      expect(start.disabled).toBe(true);
      // Even a direct submit event cannot bypass the preserved checks.
      fireEvent.submit(start.closest("form")!);
      await waitFor(() => expect(start.getAttribute("aria-busy")).not.toBe("true"));
      expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(false);
    },
  );

  it("keeps tool-only Create conservative until trusted discovery resolves", async () => {
    let resolveTools!: (response: Response) => void;
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input) === "/mcp/tools" ? new Promise<Response>((resolve) => { resolveTools = resolve; }) : originalFetch(input, init));
    renderUnavailableToolDefault();
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Tool");
    fireEvent.change(screen.getByLabelText("Tool ID"), { target: { value: "jira.get_issue" } });
    const start = screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    await act(async () => resolveTools(toolDiscoveryResponse));
    await waitFor(() => expect(start.disabled).toBe(false));
  });

  it.each(["tools", "materialized tools", "mixed", "unknown", "explicit runtime", "finishing", "review_only"])(
    "resolves tool-only Create preset %s before deciding agent admission", async (kind) => {
      const originalFetch = fetchSpy.getMockImplementation()!;
      const preset = { slug: "tool-check", title: "Tool check", description: "", tags: [], inputs: [] };
      const generatedSteps = [{ type: "tool", tool: { id: kind === "unknown" ? "unknown.operation" : "jira.get_issue", inputs: {} },
        ...(kind === "explicit runtime" ? { runtime: { mode: "codex_cli" } } : {}),
      }, ...(kind === "mixed" ? [{ type: "skill", instructions: "Analyze it.", skill: { id: "auto" } }] : [])];
      fetchSpy.mockImplementation(routeFetch([
        [/^\/api\/presets$/, () => new Response(JSON.stringify({ items: [preset] }))],
        [/^\/api\/presets\/tool-check$/, () => new Response(JSON.stringify(preset))],
        [/^\/api\/presets\/tool-check:expand$/, () => new Response(JSON.stringify({
          steps: generatedSteps,
          ...(["finishing", "review_only"].includes(kind) ? { publish: { mode: "none", mergeAutomation: { enabled: true, finishMode: kind === "review_only" ? "review_only" : "merge" } } } : {}),
        }))],
      ], (_url, init, input) => originalFetch(input, init)));
      renderUnavailableToolDefault();
      const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
      selectStepType(step, "Preset");
      await screen.findByRole("option", { name: "Tool check" });
      fireEvent.change(within(step).getByLabelText("Preset Template"), { target: { value: "tool-check" } });
      if (kind === "materialized tools") {
        fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
        await screen.findByRole("button", { name: "jira.get_issue" });
      }
      const start = screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement;
      await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/mcp/tools")).toBe(true));
      expect(start.disabled).toBe(false);
      fireEvent.click(start);
      await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/presets/tool-check:expand")).toBe(true));
      if (kind === "tools" || kind === "materialized tools") {
        await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
        const request = latestCreateRequest() as { payload: { task: { runtime: Record<string, unknown>; steps: Array<Record<string, unknown>> } } };
        expect(request.payload.task.runtime).toEqual({ mode: "codex_cli", authored: false });
        expect(request.payload.task.steps[0]?.tool).toEqual({ id: "jira.get_issue", inputs: {} });
      } else {
        await waitFor(() => expect(start.getAttribute("aria-busy")).not.toBe("true"));
        expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(false);
      }
    },
  );

  it("preserves tool-only Create report contracts without an agent selector", async () => {
    renderUnavailableToolDefault();
    await chooseKnownTool();
    fireEvent.click(screen.getByLabelText("Produce report artifact"));
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = latestCreateRequest() as { payload: { task: Record<string, unknown> } };
    expect(request.payload.task.runtime).toEqual({ mode: "codex_cli", authored: false });
    expect(request.payload.task.reportOutput).toEqual({ enabled: true, required: true, reportType: "agent_run_report" });
  });

  it('keeps ordinary Create focused on steps without assessment or scanner controls', async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await screen.findByText('Step 1');
    expect(screen.queryByText(/Repository scanners/)).toBeNull();
    expect(screen.queryByLabelText('Assessment context')).toBeNull();
    expect(screen.queryByLabelText('Assessment authorization')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add assessment setup' })).toBeNull();
    fireEvent.click(screen.getByLabelText('Advanced mode'));
    expect(screen.queryByLabelText('Assessment context')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Add assessment setup' }));
    const context = await screen.findByLabelText('Assessment context');
    expect(document.activeElement?.textContent).toContain('Security assessment setup');
    const step = screen.getByText('Step 1');
    expect(step.compareDocumentPosition(context) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Advanced mode'));
    expect(screen.getByLabelText('Assessment context')).toBe(context);
  });

  it('reveals setup for an assessment Tool and hides it again when an untouched selection changes', async () => {
    toolDiscoveryResponse = new Response(JSON.stringify({ tools: [
      { name: 'security.assess', inputSchema: { type: 'object', 'x-assessment-project-defaults': true } },
      { name: 'jira.get_issue', inputSchema: { type: 'object' } },
    ] }));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText('Step 1')).closest('section')!;
    selectStepType(step, 'Tool');
    fireEvent.click(await within(step).findByRole('button', { name: 'jira.get_issue' }));
    expect(screen.queryByLabelText('Assessment context')).toBeNull();
    fireEvent.click(within(step).getByRole('button', { name: 'security.assess' }));
    expect(await screen.findByLabelText('Assessment context')).toBeTruthy();
    expect(screen.getByLabelText('Assessment authorization')).toBeTruthy();
    fireEvent.click(within(step).getByRole('button', { name: 'jira.get_issue' }));
    expect(screen.queryByLabelText('Assessment context')).toBeNull();
  });

  it('reveals setup only for a selected assessment preset, including after expansion', async () => {
    toolDiscoveryResponse = new Response(JSON.stringify({ tools: [{ name: 'security.assess', inputSchema: { type: 'object', 'x-assessment-project-defaults': true } }] }));
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, () => new Response(JSON.stringify({ items: [
        { slug: 'ordinary', title: 'Ordinary preset', description: '', tags: [], inputs: [] },
        { slug: 'review', title: 'Readiness assessment', description: '', tags: ['assessment'], inputs: [] },
      ] }))],
      [/^\/api\/presets\/review:expand$/, () => new Response(JSON.stringify({ slug: 'review', steps: [{ type: 'tool', tool: { id: 'security.assess', inputs: {} } }] }))],
    ], (_url, init, input) => original(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText('Step 1')).closest('section')!;
    selectStepType(step, 'Preset');
    await screen.findByRole('option', { name: 'Readiness assessment' });
    fireEvent.change(within(step).getByLabelText('Preset Template'), { target: { value: 'ordinary' } });
    expect(screen.queryByLabelText('Assessment context')).toBeNull();
    fireEvent.change(within(step).getByLabelText('Preset Template'), { target: { value: 'review' } });
    expect(await screen.findByLabelText('Assessment context')).toBeTruthy();
    fireEvent.click(within(step).getByRole('button', { name: 'Expand' }));
    await screen.findByRole('button', { name: 'security.assess' });
    expect(screen.getByLabelText('Assessment context')).toBeTruthy();
  });

  describe('assessment engagement review', () => {
    const review = {
      schemaVersion: 'assessment-engagement/v1', authorizationRef: 'payments-review', authorizationGeneration: 'generation-3',
      scopeDigest: 'a'.repeat(64), proposalDigest: 'b'.repeat(64),
      scope: { assessmentRef: 'payments', maxJobs: 2, maxJobSeconds: 30 },
      sections: [{ label: 'Targets and exclusions', items: ['Only payments.example.test; exclude /admin'] }, { label: 'Stop conditions', items: ['Stop when cancelled, revoked, expired, or exhausted.'] }],
      limitations: ['No active exploitation.'],
    };
    function setupReview(reply: () => Promise<Response> = async () => new Response(JSON.stringify(review))) {
      const original = fetchSpy.getMockImplementation()!;
      fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes('/settings/catalog')) return Promise.resolve(new Response(JSON.stringify({ categories: { security: [{ key: 'security.assessment_authorizations', value_version: 4, effective_value: { authorizations: [{ ref: 'payments-review', name: 'Payments authorization', enabled: true, generation: 'generation-3' }] } }] } })));
        if (url === '/api/executions/assessment-proposal') return reply();
        return original(input, init);
      });
    }
    async function prepareReview(instructions = 'Inspect only the admitted targets.') {
      const view = renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      optInAssessmentSetup();
      await screen.findByRole('option', { name: 'Payments authorization' });
      fireEvent.change(screen.getByLabelText('Assessment authorization'), { target: { value: 'payments-review' } });
      fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: instructions } });
      fireEvent.submit(document.querySelector('#queue-submit-form')!);
      return view;
    }
    const launches = () => fetchSpy.mock.calls.filter(([url, init]) => String(url) === '/api/executions' && init?.method === 'POST');
    it('holds the canonical payload for explicit review and starts exactly once', async () => {
      setupReview(); await prepareReview();
      await screen.findByText('Only payments.example.test; exclude /admin');
      expect(launches()).toHaveLength(0);
      document.querySelector<HTMLDetailsElement>('[data-create-disclosure="assessment"]')!.open = false;
      expect(screen.getByLabelText('Rules of engagement')).toBeTruthy();
      expect(screen.queryByRole('checkbox', { name: /authoriz/i })).toBeNull();
      const proposal = fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/assessment-proposal'));
      const proposed = JSON.parse(String(proposal?.[1]?.body));
      expect(proposed).not.toHaveProperty('executionId');
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      await waitFor(() => expect(launches()).toHaveLength(1));
      expect(latestCreateRequest()).toMatchObject({ payload: { ...proposed.payload, assessmentAuthorizationRef: 'payments-review', assessmentReview: review } });
      expect((latestCreateRequest().payload as Record<string, unknown>).assessmentScope).toBeUndefined();
    });
    it.each(['cancel', 'edit'])('invalidates a reviewed proposal on %s without starting', async (action) => {
      setupReview(); await prepareReview(); await screen.findByText('Only payments.example.test; exclude /admin');
      if (action === 'cancel') fireEvent.click(screen.getByRole('button', { name: 'Cancel review' }));
      else fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'A changed assessment.' } });
      await waitFor(() => expect(screen.queryByRole('button', { name: 'Start reviewed workflow' })).toBeNull());
      expect(launches()).toHaveLength(0);
      expect(screen.getByLabelText('Instructions')).toHaveProperty('value', action === 'cancel' ? 'Inspect only the admitted targets.' : 'A changed assessment.');
    });
    it('reviews the final artifact-backed payload and preserves it for launch', async () => {
      setupReview(); await prepareReview('Inspect retained evidence. '.repeat(500));
      await screen.findByText('Only payments.example.test; exclude /admin');
      const proposalIndex = fetchSpy.mock.calls.findIndex(([url]) => String(url).endsWith('/assessment-proposal'));
      const completeIndex = fetchSpy.mock.calls.findIndex(([url]) => String(url).endsWith('/complete'));
      expect(completeIndex).toBeGreaterThan(-1);
      expect(proposalIndex).toBeGreaterThan(completeIndex);
      const proposed = JSON.parse(String(fetchSpy.mock.calls[proposalIndex]![1]?.body));
      expect(proposed.payload.inputArtifactRef).toBe('art_01ACTIVEIMAGE00000000000');
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      await waitFor(() => expect(launches()).toHaveLength(1));
      const { assessmentReview, ...actual } = latestCreateRequest().payload as Record<string, unknown>;
      expect(actual).toEqual(proposed.payload); expect(assessmentReview).toEqual(review);
    });
    it('reuses the held exact review for an explicit uncertain retry after grant expiry', async () => {
      let previews = 0;
      setupReview(async () => ++previews === 1 ? new Response(JSON.stringify(review)) : new Response(JSON.stringify({ detail: 'Authorization expired' }), { status: 403 }));
      const original = fetchSpy.getMockImplementation()!; let attempts = 0;
      fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === '/api/executions' && init?.method === 'POST' && ++attempts === 1) return Promise.reject(new Error('Start acknowledgment lost'));
        return original(input, init);
      });
      await prepareReview(); await screen.findByLabelText('Rules of engagement');
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      await screen.findByText('Start acknowledgment lost');
      const first = JSON.parse(String(launches()[0]![1]?.body));
      fireEvent.submit(document.querySelector('#queue-submit-form')!);
      await waitFor(() => expect(screen.getByRole('button', { name: 'Start reviewed workflow' })).toHaveProperty('disabled', false));
      expect(attempts).toBe(1); expect(previews).toBe(1);
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      await waitFor(() => expect(launches()).toHaveLength(2));
      expect(latestCreateRequest()).toEqual(first); expect(previews).toBe(1);
    });
    it('reconciles accepted bookkeeping without re-reviewing an expired authorization', async () => {
      let previews = 0;
      setupReview(async () => ++previews === 1 ? new Response(JSON.stringify(review)) : new Response(JSON.stringify({ detail: 'Authorization expired' }), { status: 403 }));
      const original = fetchSpy.getMockImplementation()!;
      let recordedLink: unknown;
      fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/executions' && init?.method === 'POST') return Promise.resolve(new Response(JSON.stringify({ workflowId: 'mm:accepted', runId: 'run-accepted', namespace: 'default' })));
        if (url.endsWith('/art_01ACTIVEIMAGE00000000000/links')) { recordedLink = JSON.parse(String(init?.body)); return Promise.resolve(new Response(JSON.stringify({ detail: 'Link acknowledgment lost' }), { status: 503 })); }
        if (url === '/api/artifacts/art_01ACTIVEIMAGE00000000000') return Promise.resolve(new Response(JSON.stringify({ links: [recordedLink] })));
        return original(input, init);
      });
      await prepareReview('Inspect retained evidence. '.repeat(500)); await screen.findByLabelText('Rules of engagement');
      fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      await screen.findByText(/Follow-up bookkeeping did not finish/);
      fireEvent.submit(document.querySelector('#queue-submit-form')!);
      await waitFor(() => expect(navigateTo).toHaveBeenCalled());
      expect(previews).toBe(1); expect(launches()).toHaveLength(1);
    });
    it('retains a failed preview draft and retries without creating a workflow early', async () => {
      let attempts = 0;
      setupReview(async () => ++attempts === 1 ? new Response(JSON.stringify({ detail: 'Authorization changed. Review again.' }), { status: 409 }) : new Response(JSON.stringify(review)));
      await prepareReview();
      await screen.findByText(/Authorization changed. Review again./);
      expect(launches()).toHaveLength(0);
      expect(screen.getByLabelText('Assessment authorization')).toHaveProperty('value', 'payments-review');
      fireEvent.submit(document.querySelector('#queue-submit-form')!);
      await screen.findByText('Only payments.example.test; exclude /admin');
      expect(attempts).toBe(2); expect(launches()).toHaveLength(0);
      fireEvent.click(screen.getByRole('button', { name: 'Cancel review' }));
    });
    it('ignores a late preview after navigation away and back', async () => {
      let finish!: (response: Response) => void;
      setupReview(() => new Promise(resolve => { finish = resolve; }));
      const view = await prepareReview(); await screen.findByText('Preparing rules of engagement…');
      view.unmount(); window.history.pushState({}, '', '/workflows'); window.history.pushState({}, '', '/workflows/new');
      renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      await act(async () => finish(new Response(JSON.stringify(review))));
      expect(screen.queryByRole('button', { name: 'Start reviewed workflow' })).toBeNull(); expect(launches()).toHaveLength(0);
    });
    it.each([['rerun', false], ['rerun', true], ['edit', true], ['compare', true]] as const)('preserves historical authority and binds changed %s inputs to their source (changed=%s)', async (mode, changed) => {
      setupReview();
      window.history.pushState({}, '', `/workflows/new?rerunExecutionId=mm%3Aengagement-history${mode === 'rerun' ? '' : `&mode=${mode}`}`);
      const original = fetchSpy.getMockImplementation()!;
      fetchSpy.mockImplementation(routeFetch([
        [/^\/api\/executions\/mm%3Aengagement-history\?/, () => new Response(JSON.stringify({ workflowId: 'mm:engagement-history', runId: 'recorded-run', workflowType: 'MoonMind.UserWorkflow', state: 'completed', actions: { canRerun: true, canEditForRerun: true }, inputParameters: { assessmentAuthorizationRef: 'payments-review', assessmentReview: review, assessmentScope: review.scope, workflow: { instructions: 'Original assessment.', runtime: { mode: 'codex_cli', profileId: 'profile:codex-default' }, publish: { mode: 'none' } } } }))],
        [/^\/api\/executions\/mm%3Aengagement-history\/update$/, () => new Response(JSON.stringify({ applied: 'immediately' }))],
      ], (_url, init, input) => original(input, init)));
      renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      await screen.findByLabelText('Recorded rules of engagement');
      if (changed) fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'Changed assessment.' } });
      fireEvent.submit(document.querySelector('#queue-submit-form')!);
      if (changed) {
        await screen.findByLabelText('Rules of engagement');
        const proposal = fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/assessment-proposal'));
        const body = JSON.parse(String(proposal?.[1]?.body));
        if (mode === 'compare') expect(body).not.toHaveProperty('executionId');
        else expect(body.executionId).toBe('mm:engagement-history');
        expect(body.payload).not.toHaveProperty('executionId');
        expect(body.payload.assessmentScope).toBeUndefined(); expect(body.payload.assessmentReview).toBeUndefined();
        fireEvent.click(screen.getByRole('button', { name: 'Start reviewed workflow' }));
      }
      if (mode === 'compare') {
        await waitFor(() => expect(launches()).toHaveLength(1));
        expect(latestCreateRequest()).toMatchObject({ payload: { assessmentReview: review, task: { comparison: { sourceWorkflowId: 'mm:engagement-history' } } } });
        return;
      }
      await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url).endsWith('/mm%3Aengagement-history/update'))).toBe(true));
      const update = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/mm%3Aengagement-history/update'))?.[1]?.body));
      expect(update.updateName).toBe('RequestRerun');
      if (changed) expect(update.parametersPatch.assessmentReview).toEqual(review);
      else { expect(update.parametersPatch).toBeUndefined(); expect(fetchSpy.mock.calls.some(([url]) => String(url).endsWith('/assessment-proposal'))).toBe(false); }
    });
    it('ignores a late proposal after editing the draft', async () => {
      let finish!: (response: Response) => void;
      setupReview(() => new Promise(resolve => { finish = resolve; })); await prepareReview();
      await screen.findByText('Preparing rules of engagement…');
      fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'Changed while preparing.' } });
      await act(async () => finish(new Response(JSON.stringify(review))));
      expect(screen.queryByRole('button', { name: 'Start reviewed workflow' })).toBeNull();
      expect(launches()).toHaveLength(0);
    });
  });

  it("loads assessment context into ordinary schema fields and preserves explicit overrides across a failed Create retry", async () => {
    const snapshot: AssessmentProjectSnapshot = {
      schemaVersion: 'assessment-project/v1', projectId: 'payments', projectName: 'Payments',
      environmentId: 'prod', environmentName: 'Production', sourceVersion: 2,
      purpose: 'Review payments', boundaries: 'Payment API only', digest: 'a'.repeat(64),
      configuration: { ...createAssessmentEnvironment(), id: 'prod', name: 'Production', assets: ['saved-api'], artifactRefs: ['art_report'] },
    };
    const schema = {
      type: 'object', 'x-assessment-project-defaults': true,
      $defs: { Scope: { type: 'object', title: 'Scope' }, Budget: { type: 'object', title: 'Budget' } },
      properties: {
        scope: { $ref: '#/$defs/Scope' }, budget: { $ref: '#/$defs/Budget' },
        reportRefs: { type: 'array', title: 'Report references' }, tools: { type: 'array', title: 'Tools' },
        credentialRefs: { type: 'array' }, networkRefs: { type: 'array' },
        assessmentProject: { type: 'object', title: 'Assessment project', readOnly: true },
      }, required: ['scope', 'budget', 'tools', 'credentialRefs', 'networkRefs'],
    };
    toolDiscoveryResponse = { ok: true, json: async () => ({ tools: [{ name: 'security.assess', inputSchema: schema }] }) } as Response;
    const original = fetchSpy.getMockImplementation()!;
    let attempts = 0;
    fetchSpy.mockImplementation(routeFetch([
      ["/settings/catalog", () => ({ categories: { security: [{ key: 'security.assessment_projects', value_version: 2, effective_value: { projects: [{ id: 'payments', name: 'Payments', purpose: snapshot.purpose, boundaries: snapshot.boundaries, environments: [snapshot.configuration] }] } }] } })],
      [/\/assessment-projects\/resolve$/, () => ({ snapshot, gaps: [] })],
      [(url, init) => url === '/api/executions' && init?.method === 'POST' && ++attempts === 1, () => new Response(JSON.stringify({ detail: 'Temporary admission rejection' }), { status: 422 })],
    ], (_url, init, input) => original(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    optInAssessmentSetup();
    await screen.findByRole('option', { name: 'Payments' });
    fireEvent.change(screen.getByLabelText('Assessment system'), { target: { value: 'payments' } });
    fireEvent.change(screen.getByLabelText('Assessment environment'), { target: { value: 'prod' } });
    fireEvent.click(screen.getByRole('button', { name: 'Load assessment context' }));
    await screen.findByLabelText('Frozen assessment context');
    const step = (await screen.findByText('Step 1')).closest('section') as HTMLElement;
    fireEvent.change(within(step).getByLabelText('Instructions'), { target: { value: 'Assess retained reports.' } });
    selectStepType(step, 'Tool');
    fireEvent.click(await within(step).findByRole('button', { name: 'security.assess' }));
    fireEvent.click(within(step).getByRole('button', { name: 'Apply assessment defaults' }));
    expect(JSON.parse((within(step).getByLabelText('Scope') as HTMLTextAreaElement).value)).toEqual({ assets: ['saved-api'], exclusions: [] });
    expect((within(step).getByLabelText('Assessment project') as HTMLTextAreaElement).readOnly).toBe(true);
    fireEvent.change(within(step).getByLabelText('Scope'), { target: { value: JSON.stringify({ assets: ['explicit-api'], exclusions: [] }) } });
    fireEvent.click(within(step).getByRole('button', { name: 'Apply assessment defaults' }));
    fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
    await waitFor(() => expect(attempts).toBe(1));
    await screen.findByText(/Temporary admission rejection/);
    expect(screen.getByLabelText('Frozen assessment context').textContent).toContain('Payments');
    fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
    await waitFor(() => expect(attempts).toBe(2));
    expect(latestCreateRequest()).toMatchObject({ payload: { assessmentProject: snapshot, task: { steps: [{ tool: { inputs: { scope: { assets: ['explicit-api'] }, budget: snapshot.configuration.budget, reportRefs: ['art_report'], credentialRefs: [], networkRefs: [], assessmentProject: snapshot } } }] } } });
  });

  it.each([
    ['edit for rerun', '&mode=edit'],
    ['rerun', ''],
  ])('preserves historical assessment context through %s and supports explicit removal', async (_label, modeQuery) => {
    const snapshot: AssessmentProjectSnapshot = {
      schemaVersion: 'assessment-project/v1', projectId: 'historical', projectName: 'Historical system',
      environmentId: 'prod', environmentName: 'Production', sourceVersion: 1,
      purpose: 'Review history', boundaries: 'Historical boundary', digest: 'b'.repeat(64),
      configuration: { ...createAssessmentEnvironment(), id: 'prod', name: 'Production', assets: ['historical-api'] },
    };
    window.history.pushState({}, 'Historical context', `/workflows/new?rerunExecutionId=mm%3Aassessment-history${modeQuery}`);
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/executions\/mm%3Aassessment-history\?/, () => ({
        workflowId: 'mm:assessment-history', runId: 'recorded-run', workflowType: 'MoonMind.UserWorkflow', state: 'completed',
        actions: { canRerun: true, canEditForRerun: true },
        inputParameters: { assessmentProject: snapshot, workflow: { instructions: 'Review the recorded assessment.', runtime: { mode: 'codex_cli', profileId: 'profile:codex-default' }, publish: { mode: 'none' } } },
      })],
      [/^\/api\/executions\/mm%3Aassessment-history\/update$/, { applied: 'immediately' }],
      ["/settings/catalog", { categories: { security: [{ key: 'security.assessment_projects', value_version: 9, effective_value: { projects: [] } }] } }],
    ], (_url, init, input) => original(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    expect((await screen.findByLabelText('Frozen assessment context')).textContent).toContain('historical-api');
    expect(fetchSpy.mock.calls.some(([url]) => String(url).includes('/assessment-projects/resolve'))).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Remove assessment context' }));
    fireEvent.submit(document.querySelector('#queue-submit-form')!);
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === '/api/executions/mm%3Aassessment-history/update')).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === '/api/executions/mm%3Aassessment-history/update');
    expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({ updateName: 'RequestRerun', parametersPatch: { assessmentProject: null } });
  });

  it('retains pending context overrides when switching away from an assessment Tool and collapsing setup', async () => {
    toolDiscoveryResponse = new Response(JSON.stringify({ tools: [
      { name: 'security.assess', inputSchema: { type: 'object' } },
      { name: 'jira.get_issue', inputSchema: { type: 'object' } },
    ] }));
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => String(input).includes('/settings/catalog')
      ? Promise.resolve(new Response(JSON.stringify({ categories: { security: [{ key: 'security.assessment_projects', value_version: 1, effective_value: { projects: [{ id: 'payments', name: 'Payments', purpose: 'Review', boundaries: 'API', environments: [{ ...createAssessmentEnvironment(), id: 'prod', name: 'Production' }] }] } }] } })))
      : original(input, init));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText('Step 1')).closest('section')!;
    selectStepType(step, 'Tool');
    fireEvent.click(await within(step).findByRole('button', { name: 'security.assess' }));
    await screen.findByRole('option', { name: 'Payments' });
    fireEvent.change(screen.getByLabelText('Assessment system'), { target: { value: 'payments' } });
    fireEvent.change(screen.getByLabelText('Assessment environment'), { target: { value: 'prod' } });
    fireEvent.change(screen.getByLabelText('Assets'), { target: { value: 'draft-api' } });
    const disclosure = document.querySelector<HTMLDetailsElement>('[data-create-disclosure="assessment"]')!;
    disclosure.open = false;
    fireEvent.click(within(step).getByRole('button', { name: 'jira.get_issue' }));
    expect(document.querySelector('[data-create-disclosure="assessment"]')).toBe(disclosure);
    expect(screen.getByLabelText('Assets')).toHaveProperty('value', 'draft-api');
    expect(screen.getByLabelText('Assessment environment')).toHaveProperty('value', 'prod');
    expect(disclosure.open).toBe(false);
    fireEvent.submit(document.querySelector('#queue-submit-form')!);
    await screen.findByText('Load the selected assessment context before starting the workflow.');
    expect(disclosure.open).toBe(true);
    expect(fetchSpy.mock.calls.some(([url, options]) => String(url) === '/api/executions' && options?.method === 'POST')).toBe(false);
  });

  it('blocks workflow submission while an assessment environment selection is unresolved', async () => {
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => String(input).includes('/settings/catalog')
      ? Promise.resolve({ ok: true, json: async () => ({ categories: { security: [{ key: 'security.assessment_projects', value_version: 1, effective_value: { projects: [{ id: 'payments', name: 'Payments', purpose: 'Review', boundaries: 'API', environments: [{ ...createAssessmentEnvironment(), id: 'prod', name: 'Production' }] }] } }] } }) } as Response)
      : original(input, init));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    optInAssessmentSetup();
    await screen.findByRole('option', { name: 'Payments' });
    fireEvent.change(screen.getByLabelText('Assessment system'), { target: { value: 'payments' } });
    fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'Review assessment.' } });
    const disclosure = document.querySelector<HTMLDetailsElement>('[data-create-disclosure="assessment"]')!;
    disclosure.open = false;
    fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
    await screen.findByText('Load the selected assessment context before starting the workflow.');
    expect(disclosure.open).toBe(true);
    expect(fetchSpy.mock.calls.some(([url, options]) => String(url) === '/api/executions' && options?.method === 'POST')).toBe(false);
  });

  it('does not overwrite incomplete advanced Tool JSON when assessment context changes', async () => {
    const configuration = { ...createAssessmentEnvironment(), id: 'prod', name: 'Production', assets: ['api'] };
    const snapshot = { schemaVersion: 'assessment-project/v1', projectId: 'payments', projectName: 'Payments', environmentId: 'prod', environmentName: 'Production', sourceVersion: 2, purpose: 'Review', boundaries: 'API', digest: 'a'.repeat(64), configuration };
    toolDiscoveryResponse = { ok: true, json: async () => ({ tools: [{ name: 'security.assess', inputSchema: { 'x-assessment-project-defaults': true, type: 'object', properties: { scope: { type: 'object' }, assessmentProject: { type: 'object', readOnly: true } } } }] }) } as Response;
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      ["/settings/catalog", () => ({ categories: { security: [{ key: 'security.assessment_projects', value_version: 2, effective_value: { projects: [{ id: 'payments', name: 'Payments', purpose: 'Review', boundaries: 'API', environments: [configuration] }] } }] } })],
      [/\/assessment-projects\/resolve$/, () => ({ snapshot, gaps: [] })],
    ], (_url, init, input) => original(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    optInAssessmentSetup();
    await screen.findByRole('option', { name: 'Payments' });
    fireEvent.change(screen.getByLabelText('Assessment system'), { target: { value: 'payments' } });
    fireEvent.change(screen.getByLabelText('Assessment environment'), { target: { value: 'prod' } });
    fireEvent.click(screen.getByRole('button', { name: 'Load assessment context' }));
    await screen.findByLabelText('Frozen assessment context');
    const step = (await screen.findByText('Step 1')).closest('section') as HTMLElement;
    selectStepType(step, 'Tool');
    fireEvent.click(await within(step).findByRole('button', { name: 'security.assess' }));
    fireEvent.click(within(step).getByText('Edit JSON'));
    fireEvent.change(within(step).getByLabelText('Tool Inputs (JSON object)'), { target: { value: '{"scope": {"assets": [' } });
    expect((within(step).getByRole('button', { name: 'Apply assessment defaults' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Remove assessment context' }));
    expect((within(step).getByLabelText('Tool Inputs (JSON object)') as HTMLTextAreaElement).value).toBe('{"scope": {"assets": [');
  });

  it('exposes organisational evidence only for the selected assessment Tool and preserves requests in submitted inputs', async () => {
    toolDiscoveryResponse = { ok: true, json: async () => ({ tools: [{ name: 'security.assess', inputSchema: { type: 'object', properties: { controlAssessment: { type: 'object' } } } }] }) } as Response;
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    expect(screen.queryByText('Organisational evidence requests and review')).toBeNull();
    const step = (await screen.findByText('Step 1')).closest('section') as HTMLElement;
    fireEvent.change(within(step).getByLabelText('Instructions'), { target: { value: 'Review organisational evidence.' } });
    selectStepType(step, 'Tool');
    fireEvent.click(await within(step).findByRole('button', { name: 'security.assess' }));
    fireEvent.click(within(step).getByText('Edit JSON'));
    const editor = within(step).getByLabelText('Tool Inputs (JSON object)') as HTMLTextAreaElement;
    fireEvent.change(editor, { target: { value: JSON.stringify({ controlAssessment: { requirements: [{ id: 'policy', organisationalEvidence: [] }] } }) } });
    fireEvent.click(within(step).getByText('Organisational evidence requests and review'));
    fireEvent.change(within(step).getByLabelText('Import organisational evidence'), { target: { files: [new File(['Synthetic policy'], 'policy.txt', { type: 'text/plain' })] } });
    fireEvent.click(within(step).getByRole('button', { name: 'Upload evidence' }));
    await within(step).findByText('art_01ACTIVEIMAGE00000000000');
    fireEvent.click(within(step).getByRole('button', { name: 'Upload evidence' }));
    await waitFor(() => expect(within(step).getByRole('button', { name: 'Upload evidence' })).toBeTruthy());
    expect(fetchSpy.mock.calls.filter(([url, init]) => String(url) === '/api/artifacts' && init?.method === 'POST')).toHaveLength(1);
    fireEvent.change(within(step).getByLabelText('Evidence requirement'), { target: { value: '0' } });
    fireEvent.click(within(step).getByRole('button', { name: 'Add evidence request' }));
    expect(JSON.parse(editor.value).controlAssessment.requirements[0].organisationalEvidence[0].revisions).toEqual([]);
    const completeInputs = editor.value;
    fireEvent.change(editor, { target: { value: '{"controlAssessment":' } });
    expect(within(step).getByText('Correct the Tool input JSON before editing evidence. Existing inputs are preserved.')).toBeTruthy();
    expect((within(step).getByRole('button', { name: 'Add evidence request' }).closest('fieldset') as HTMLFieldSetElement).disabled).toBe(true);
    expect(editor.value).toBe('{"controlAssessment":');
    fireEvent.change(editor, { target: { value: completeInputs } });
    fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url, init]) => String(url) === '/api/executions' && init?.method === 'POST')).toBe(true));
    expect(latestCreateRequest()).toMatchObject({ payload: { task: { steps: [{ tool: { inputs: { controlAssessment: { requirements: [{ id: 'policy', organisationalEvidence: [{ id: 'evidence-1', revisions: [] }] }] } } } }] } } });
  });

  describe('assessment reference aliases in Advanced JSON', () => {
    async function prepareAssessmentTool() {
      const configuration = { ...createAssessmentEnvironment(), id: 'prod', name: 'Production', assets: ['api'], artifactRefs: ['art_saved'] };
      const snapshot = { schemaVersion: 'assessment-project/v1', projectId: 'payments', projectName: 'Payments', environmentId: 'prod', environmentName: 'Production', sourceVersion: 2, purpose: 'Review', boundaries: 'API', digest: 'a'.repeat(64), configuration };
      toolDiscoveryResponse = { ok: true, json: async () => ({ tools: [{ name: 'security.assess', inputSchema: {
        'x-assessment-project-defaults': true, type: 'object', properties: {
          scope: { type: 'object' }, budget: { type: 'object' }, reportRefs: { type: 'array' },
          credentialRefs: { type: 'array' }, networkRefs: { type: 'array' }, tools: { type: 'array' },
          reviewRef: { type: 'string' }, assessmentProject: { type: 'object', readOnly: true },
        }, required: ['scope', 'budget', 'tools', 'credentialRefs', 'networkRefs'],
      } }] }) } as Response;
      const original = fetchSpy.getMockImplementation()!;
      fetchSpy.mockImplementation(routeFetch([
        ["/settings/catalog", () => ({ categories: { security: [{ key: 'security.assessment_projects', value_version: 2, effective_value: { projects: [{ id: 'payments', name: 'Payments', purpose: 'Review', boundaries: 'API', environments: [configuration] }] } }] } })],
        [/\/assessment-projects\/resolve$/, () => ({ snapshot, gaps: [] })],
      ], (_url, init, input) => original(input, init)));
      renderWithClient(<WorkflowStartPage payload={mockPayload} />);
      optInAssessmentSetup();
      await screen.findByRole('option', { name: 'Payments' });
      fireEvent.change(screen.getByLabelText('Assessment system'), { target: { value: 'payments' } });
      fireEvent.change(screen.getByLabelText('Assessment environment'), { target: { value: 'prod' } });
      fireEvent.click(screen.getByRole('button', { name: 'Load assessment context' }));
      await screen.findByLabelText('Frozen assessment context');
      const step = (await screen.findByText('Step 1')).closest('section') as HTMLElement;
      fireEvent.change(within(step).getByLabelText('Instructions'), { target: { value: 'Review existing assessment evidence.' } });
      selectStepType(step, 'Tool');
      fireEvent.click(await within(step).findByRole('button', { name: 'security.assess' }));
      fireEvent.click(within(step).getByText('Edit JSON'));
      return step;
    }
    it.each([{ reports: [] as string[] }, { reports: ['art_authored'] }])('keeps report_refs $reports and explicit empty grant aliases through defaults and submission', async ({ reports }) => {
      const step = await prepareAssessmentTool();
      const editor = within(step).getByLabelText('Tool Inputs (JSON object)') as HTMLTextAreaElement;
      fireEvent.change(editor, { target: { value: JSON.stringify({ report_refs: reports, credential_refs: [], network_refs: [], reviewRef: 'art_review' }) } });
      fireEvent.click(within(step).getByRole('button', { name: 'Apply assessment defaults' }));
      const authored = JSON.parse(editor.value);
      expect(authored).toMatchObject({ reportRefs: reports, credentialRefs: [], networkRefs: [], tools: reports.length ? ['retained-report'] : [] });
      for (const alias of ['report_refs', 'credential_refs', 'network_refs']) expect(authored).not.toHaveProperty(alias);
      fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
      await waitFor(() => expect(fetchSpy.mock.calls.some(([url, init]) => String(url) === '/api/executions' && init?.method === 'POST')).toBe(true));
      expect(latestCreateRequest()).toMatchObject({ payload: { task: { steps: [{ tool: { inputs: { reportRefs: reports, credentialRefs: [], networkRefs: [], tools: reports.length ? ['retained-report'] : [] } } }] } } });
    });
    it.each([{ reports: [] as string[] }, { reports: ['art_conflict'] }])('blocks duplicate report aliases with $reports without choosing a winner', async ({ reports }) => {
      const step = await prepareAssessmentTool();
      const editor = within(step).getByLabelText('Tool Inputs (JSON object)') as HTMLTextAreaElement;
      const inputs = { scope: { assets: ['api'] }, budget: { baseSeconds: 60, maxSeconds: 120, progressStallSeconds: 60 }, tools: [], reviewRef: 'art_review', reportRefs: [], report_refs: reports, credentialRefs: [], networkRefs: [] };
      fireEvent.change(editor, { target: { value: JSON.stringify(inputs) } });
      expect((within(step).getByRole('button', { name: 'Apply assessment defaults' }) as HTMLButtonElement).disabled).toBe(true);
      // Reselecting the same Tool must not filter away the conflicting alias.
      fireEvent.click(within(step).getByRole('button', { name: 'security.assess' }));
      fireEvent.click(within(step).getByText('Edit JSON'));
      fireEvent.click(screen.getByRole('button', { name: 'Start Workflow' }));
      await waitFor(() => expect(screen.getAllByText(/Specify only one of reportRefs and report_refs/).length).toBeGreaterThan(0));
      expect(JSON.parse((within(step).getByLabelText('Tool Inputs (JSON object)') as HTMLTextAreaElement).value)).toEqual(inputs);
      expect(fetchSpy.mock.calls.some(([url, init]) => String(url) === '/api/executions' && init?.method === 'POST')).toBe(false);
    });
  });

  it("groups and filters trusted Tool choices", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Tool");

    expect(await within(step).findByText("Jira")).toBeTruthy();
    expect(within(step).getByText("GitHub")).toBeTruthy();
    expect(within(step).getByRole("button", { name: /jira.get_issue/ }))
      .toBeTruthy();
    fireEvent.change(within(step).getByLabelText("Search Tools"), {
      target: { value: "pull" },
    });

    expect(within(step).queryByRole("button", { name: /jira.get_issue/ }))
      .toBeNull();
    fireEvent.click(
      within(step).getByRole("button", {
        name: /github.create_pull_request/,
      }),
    );
    expect((within(step).getByLabelText("Tool ID") as HTMLInputElement).value)
      .toBe("github.create_pull_request");
  });

  it("submits trusted Tool required capabilities with manual Tool steps", async () => {
    toolDiscoveryResponse = {
      ok: true,
      json: async () => ({
        tools: [
          {
            name: "jira.get_issue",
            description: "Fetch a Jira issue.",
            inputSchema: { type: "object" },
            requiredCapabilities: ["jira"],
          },
        ],
      }),
    } as Response;
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Fetch the Jira issue with the trusted Tool." },
    });
    selectStepType(step, "Tool");
    fireEvent.click(
      await within(step).findByRole("button", { name: /jira.get_issue/ }),
    );
    await waitFor(() => {
      expect((within(step).getByLabelText("Tool ID") as HTMLInputElement).value)
        .toBe("jira.get_issue");
    });
    fireEvent.change(within(step).getByLabelText("Tool Inputs (JSON object)"), {
      target: { value: '{"issueKey":"MM-944"}' },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        requiredCapabilities?: string[];
        task: { steps: Array<{ tool?: Record<string, unknown> }> };
      };
    };
    expect(request.payload.requiredCapabilities).toContain("jira");
    expect(request.payload.task.steps[0]?.tool).toEqual({
      type: "tool",
      id: "jira.get_issue",
      inputs: { issueKey: "MM-944" },
      requiredCapabilities: ["jira"],
    });
  });

  it("does not derive Git for a Jira-only Tool workflow without repository context", async () => {
    toolDiscoveryResponse = {
      ok: true,
      json: async () => ({
        tools: [
          {
            name: "jira.get_issue",
            description: "Fetch a Jira issue.",
            inputSchema: { type: "object" },
            requiredCapabilities: ["jira"],
          },
        ],
      }),
    } as Response;
    renderWithClient(<WorkflowStartPage payload={withoutDefaultRepository()} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Fetch the Jira issue without repository checkout." },
    });
    selectStepType(step, "Tool");
    fireEvent.click(
      await within(step).findByRole("button", { name: /jira.get_issue/ }),
    );
    fireEvent.change(within(step).getByLabelText("Tool Inputs (JSON object)"), {
      target: { value: '{"issueKey":"MM-945"}' },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        repository?: string;
        requiredCapabilities?: string[];
        task: { steps: Array<{ tool?: Record<string, unknown> }> };
      };
    };
    expect(request.payload.repository).toBeUndefined();
    // A blank source submits save-only, so no PR publication demands gh.
    expect(request.payload.requiredCapabilities).toEqual(["jira"]);
    expect(request.payload.task.steps[0]?.tool).toEqual({
      type: "tool",
      id: "jira.get_issue",
      inputs: { issueKey: "MM-945" },
      requiredCapabilities: ["jira"],
    });
  });

  it("does not derive Git after clearing the repository with a default configured", async () => {
    toolDiscoveryResponse = {
      ok: true,
      json: async () => ({
        tools: [
          {
            name: "jira.get_issue",
            description: "Fetch a Jira issue.",
            inputSchema: { type: "object" },
            requiredCapabilities: ["jira"],
          },
        ],
      }),
    } as Response;
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    fireEvent.change(await screen.findByLabelText(/^Repository$/), {
      target: { value: "" },
    });

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Fetch the Jira issue without repository checkout." },
    });
    selectStepType(step, "Tool");
    fireEvent.click(
      await within(step).findByRole("button", { name: /jira.get_issue/ }),
    );
    fireEvent.change(within(step).getByLabelText("Tool Inputs (JSON object)"), {
      target: { value: '{"issueKey":"MM-945"}' },
    });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        repository?: string;
        requiredCapabilities?: string[];
        task: {
          git?: Record<string, unknown>;
          steps: Array<{ tool?: Record<string, unknown> }>;
        };
      };
    };
    expect(request.payload.repository).toBeUndefined();
    // A blank source submits save-only, so no PR publication demands gh.
    expect(request.payload.requiredCapabilities).toEqual(["jira"]);
    expect(request.payload.task.git).toBeUndefined();
    expect(request.payload.task.steps[0]?.tool).toEqual({
      type: "tool",
      id: "jira.get_issue",
      inputs: { issueKey: "MM-945" },
      requiredCapabilities: ["jira"],
    });
  });

  it("submits an authored MM-577 Skill step with agentic controls", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Skill");
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Implement MM-577 with the agentic Skill workflow." },
    });
    fireEvent.change(within(step).getByRole("combobox", { name: /skill/i }), {
      target: { value: "moonspec-orchestrate" },
    });

    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(
      within(step).getByLabelText("Step 1 Skill Args (optional JSON object)"),
      {
        target: { value: '{"issueKey":"MM-577","mode":"runtime"}' },
      },
    );
    // MM-936: capabilities are authored through the always-visible "Add to step"
    // chip menu rather than a freeform CSV field.
    const addToStep = within(step).getByRole("button", {
      name: "Add to Step 1",
    });
    fireEvent.click(addToStep);
    fireEvent.click(
      within(step).getByRole("menuitem", { name: /Git repository/ }),
    );
    fireEvent.click(addToStep);
    fireEvent.click(within(step).getByRole("menuitem", { name: /^Jira/ }));

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: {
        requiredCapabilities?: string[];
        task: {
          tool: Record<string, unknown>;
          skill: Record<string, unknown>;
        };
      };
    };
    expect(request.payload.requiredCapabilities).toEqual([
      "git",
      "gh",
      "jira",
    ]);
    expect(request.payload.task.tool).toEqual({
      type: "skill",
      name: "moonspec-orchestrate",
      inputs: {
        issueKey: "MM-577",
        mode: "runtime",
      },
      requiredCapabilities: ["git", "jira"],
    });
    expect(request.payload.task.skill).toEqual({
      id: "moonspec-orchestrate",
      inputs: {
        issueKey: "MM-577",
        mode: "runtime",
      },
      requiredCapabilities: ["git", "jira"],
    });
  });

  it("renders an always-visible Add to step menu and submits explicit capabilities without Advanced mode", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Author capabilities through the chip menu." },
    });

    // The "+" affordance is visible without toggling Advanced mode and the old
    // CSV authoring field is gone.
    expect(
      within(step).queryByLabelText(/Skill Required Capabilities/),
    ).toBeNull();
    const addToStep = within(step).getByRole("button", {
      name: "Add to Step 1",
    });
    expect(addToStep.getAttribute("title")).toBe("Add files or capabilities");

    fireEvent.click(addToStep);
    const menu = within(step).getByRole("menu", { name: "Add to step" });
    expect(within(menu).getByText("Add to step")).toBeTruthy();
    expect(within(menu).getByText("Capabilities")).toBeTruthy();
    fireEvent.click(within(step).getByRole("menuitem", { name: /^Docker/ }));

    const chip = (await within(step).findByText("Docker")).closest(
      "li",
    ) as HTMLElement;
    expect(chip).toBeTruthy();
    expect(chip.getAttribute("title")).toBe(
      "Docker: Allow container builds and Docker operations for this step.",
    );
    expect(within(step).queryByText("· docker", { exact: false })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as {
      requiredCapabilities?: string[];
    };
    expect(payload.requiredCapabilities).toContain("docker");
  });

  it("shows the image action only when step attachments are allowed and uses the existing picker", async () => {
    const clickSpy = vi.spyOn(HTMLInputElement.prototype, "click");
    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const picker = within(step).getByLabelText("Step 1 image file picker");
    fireEvent.click(within(step).getByRole("button", { name: "Add to Step 1" }));

    const menu = within(step).getByRole("menu", { name: "Add to step" });
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Image…" }));

    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(clickSpy.mock.instances[0]).toBe(picker);
    await waitFor(() => {
      expect(document.activeElement).toBe(
        within(step).getByRole("button", { name: "Add to Step 1" }),
      );
    });
    clickSpy.mockRestore();
  });

  it("attaches an image dropped onto a step and previews it as a clickable thumbnail", async () => {
    const objectUrl = "blob:mock/dropped-screenshot";
    const createObjectURL = vi.fn(() => objectUrl);
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: createObjectURL,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: revokeObjectURL,
    });

    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const screenshot = new File(["png-bytes"], "screenshot.png", {
      type: "image/png",
    });

    // Dragging files over the step surfaces the drop affordance...
    fireEvent.dragEnter(step, fileDragEventInit([screenshot]));
    fireEvent.dragOver(step, fileDragEventInit([screenshot]));
    expect(
      within(step).getByText("Drop image to attach to Step 1"),
    ).toBeTruthy();
    expect(step.className).toContain("is-attachment-drop-target");

    // ...and dropping routes through the same pipeline as the file picker.
    fireEvent.drop(step, fileDragEventInit([screenshot]));

    await waitFor(() => {
      expect(within(step).getByText("screenshot.png")).toBeTruthy();
    });
    expect(within(step).queryByText("Drop image to attach to Step 1")).toBeNull();
    expect(step.className).not.toContain("is-attachment-drop-target");

    const thumbnail = within(step).getByRole("button", {
      name: "Preview screenshot.png",
    });
    expect(thumbnail.querySelector("img")?.getAttribute("src")).toBe(objectUrl);

    fireEvent.click(thumbnail);
    const preview = screen.getByRole("dialog", {
      name: "Preview of screenshot.png",
    });
    expect(
      (within(preview).getByAltText("screenshot.png") as HTMLImageElement).getAttribute(
        "src",
      ),
    ).toBe(objectUrl);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();

    // Removing the attachment releases the object URL.
    fireEvent.click(
      within(step).getByRole("button", {
        name: "Remove Step 1 attachment screenshot.png",
      }),
    );
    await waitFor(() => {
      expect(revokeObjectURL).toHaveBeenCalledWith(objectUrl);
    });
  });

  it("rejects dropped files the attachment policy does not allow", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const notes = new File(["notes"], "notes.txt", { type: "text/plain" });
    fireEvent.drop(step, fileDragEventInit([notes]));

    expect(
      await within(step).findByText("Unsupported file type for notes.txt."),
    ).toBeTruthy();
    expect(within(step).queryByText("notes.txt")).toBeNull();
  });

  it("leaves non-file drags to the instructions textarea and clears the affordance on drag leave", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

    fireEvent.dragOver(step, {
      dataTransfer: { types: ["text/plain"], files: [], items: [] },
    });
    expect(within(step).queryByText("Drop image to attach to Step 1")).toBeNull();

    const screenshot = new File(["png-bytes"], "screenshot.png", {
      type: "image/png",
    });
    // Entering a child element and leaving it again must not flicker the
    // affordance off while the pointer is still inside the step.
    fireEvent.dragEnter(step, fileDragEventInit([screenshot]));
    fireEvent.dragEnter(step, fileDragEventInit([screenshot]));
    fireEvent.dragLeave(step, fileDragEventInit([screenshot]));
    expect(
      within(step).getByText("Drop image to attach to Step 1"),
    ).toBeTruthy();

    fireEvent.dragLeave(step, fileDragEventInit([screenshot]));
    expect(within(step).queryByText("Drop image to attach to Step 1")).toBeNull();
  });

  it("ignores dropped files when the attachment policy is disabled", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withDisabledAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const screenshot = new File(["png-bytes"], "screenshot.png", {
      type: "image/png",
    });

    fireEvent.dragEnter(step, fileDragEventInit([screenshot]));
    fireEvent.drop(step, fileDragEventInit([screenshot]));

    expect(within(step).queryByText("Drop image to attach to Step 1")).toBeNull();
    expect(within(step).queryByText("screenshot.png")).toBeNull();
  });

  it("rejects picker selections the attachment policy does not allow", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    // Overriding the picker's `accept` filter must not smuggle a file past the
    // policy check the identical drop already applies.
    fireEvent.change(await screen.findByLabelText("Step 1 image file picker"), {
      target: {
        files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
      },
    });

    expect(
      await within(step).findByText("Unsupported file type for notes.txt."),
    ).toBeTruthy();
    expect(within(step).queryByText("notes.txt")).toBeNull();
  });

  it("omits image actions from the Add to step menu when attachments are disabled", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withDisabledAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.click(within(step).getByRole("button", { name: "Add to Step 1" }));

    const menu = within(step).getByRole("menu", { name: "Add to step" });
    expect(within(menu).queryByRole("menuitem", { name: "Image…" })).toBeNull();
    expect(
      within(menu).queryByRole("menuitem", { name: "Attachment…" }),
    ).toBeNull();
    expect(
      within(menu).getByRole("menuitem", { name: /Git repository/ }),
    ).toBeTruthy();
  });

  it("supports keyboard navigation and Escape close in the Add to step menu", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const addToStep = within(step).getByRole("button", {
      name: "Add to Step 1",
    });

    fireEvent.click(addToStep);
    const menu = within(step).getByRole("menu", { name: "Add to step" });
    const gitItem = within(menu).getByRole("menuitem", {
      name: /Git repository/,
    });
    const jiraItem = within(menu).getByRole("menuitem", { name: /^Jira/ });
    const customItem = within(menu).getByRole("menuitem", {
      name: "Custom capability…",
    });

    await waitFor(() => {
      expect(document.activeElement).toBe(gitItem);
    });

    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(jiraItem);

    fireEvent.keyDown(document, { key: "End" });
    expect(document.activeElement).toBe(customItem);

    fireEvent.keyDown(document, { key: "Home" });
    expect(document.activeElement).toBe(gitItem);

    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(customItem);

    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => {
      expect(within(step).queryByRole("menu", { name: "Add to step" }))
        .toBeNull();
    });
    await waitFor(() => {
      expect(document.activeElement).toBe(addToStep);
    });
  });

  it("removes explicit capability chips but keeps derived chips locked", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;

    // Publishing as a PR contributes a derived, non-removable gh chip.
    const derivedChip = (
      await within(step).findByText("GitHub CLI / PRs")
    ).closest("li") as HTMLElement;
    expect(within(derivedChip).queryByText("· from publish mode")).toBeNull();
    expect(derivedChip.getAttribute("title")).toContain("from publish mode");
    fireEvent.focus(
      within(derivedChip).getByRole("button", {
        name: "GitHub CLI / PRs capability provenance",
      }),
    );
    expect(
      await within(derivedChip).findByText(
        /This capability is required from publish mode/,
      ),
    ).toBeTruthy();
    expect(
      within(derivedChip).queryByRole("button", {
        name: /Remove GitHub CLI \/ PRs capability/,
      }),
    ).toBeNull();

    // The publish-derived gh option is disabled in the menu so the UI never
    // silently drops a backend-required capability.
    fireEvent.click(within(step).getByRole("button", { name: "Add to Step 1" }));
    expect(
      (
        within(step).getByRole("menuitem", {
          name: /GitHub CLI \/ PRs/,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);

    // An explicitly added capability is removable.
    fireEvent.click(within(step).getByRole("menuitem", { name: /^Jira/ }));
    const removeJira = await within(step).findByRole("button", {
      name: "Remove Jira capability from Step 1",
    });
    fireEvent.click(removeJira);
    await waitFor(() => {
      expect(within(step).queryByText("Jira")).toBeNull();
    });
  });

  it("derives GitHub access for branch publication like PR publication", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Merge main into the pull request branch and push." },
    });
    fireEvent.change(screen.getByLabelText("Publish Mode"), {
      target: { value: "branch" },
    });
    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const derivedChip = (
      await within(step).findByText("GitHub CLI / PRs")
    ).closest("li") as HTMLElement;
    expect(derivedChip.getAttribute("title")).toContain("from publish mode");

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.publishMode).toBe("branch");
    expect(payload.requiredCapabilities).toEqual(["git", "gh"]);
  });

  it("does not derive GitHub access when publication is off", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Summarize the repository without publishing." },
    });
    fireEvent.change(screen.getByLabelText("Publish Mode"), {
      target: { value: "none" },
    });
    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    expect(within(step).queryByText("GitHub CLI / PRs")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });

    const payload = latestCreateRequest().payload as Record<string, unknown>;
    expect(payload.publishMode).toBe("none");
    expect(payload.requiredCapabilities).toEqual(["git"]);
  });

  it("renders selected images and capability chips in one compact step context bar", async () => {
    renderWithClient(
      <WorkflowStartPage payload={withImageOnlyAttachmentPolicy()} />,
    );

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    const file = new File(["wireframe"], "wireframe.png", {
      type: "image/png",
      lastModified: 7,
    });
    fireEvent.change(within(step).getByLabelText("Step 1 image file picker"), {
      target: { files: [file] },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Add to Step 1" }));
    fireEvent.click(within(step).getByRole("menuitem", { name: /^Docker/ }));

    const imageChip = await within(step).findByText("wireframe.png");
    const capabilityChip = await within(step).findByText("Docker");
    const contextBar = imageChip.closest(".queue-step-context-bar");
    expect(contextBar).toBeTruthy();
    expect(capabilityChip.closest(".queue-step-context-bar")).toBe(contextBar);
    expect(within(contextBar as HTMLElement).getByText("Step 1")).toBeTruthy();
    expect(
      within(contextBar as HTMLElement).getByRole("button", {
        name: "Remove Step 1 attachment wireframe.png",
      }),
    ).toBeTruthy();
    expect(
      within(contextBar as HTMLElement).getByRole("button", {
        name: "Remove Docker capability from Step 1",
      }),
    ).toBeTruthy();
  });

  it("renders selected preset capabilities as derived non-removable chips", async () => {
    const defaultFetch = fetchSpy.getMockImplementation();
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/presets/speckit-demo") {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            slug: "speckit-demo",
            title: "Spec Kit Demo",
            description: "Seed a two-step planning flow.",
            latestVersion: "1.2.3",
            version: "1.2.3",
            requiredCapabilities: ["jira"],
            inputs: [],
          }),
        } as Response);
      }
      if (url === "/api/presets") {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [
              {
                slug: "speckit-demo",
                title: "Spec Kit Demo",
                description: "Seed a two-step planning flow.",
                latestVersion: "1.2.3",
                version: "1.2.3",
                requiredCapabilities: ["jira"],
                inputs: [],
              },
            ],
          }),
        } as Response);
      }
      return defaultFetch
        ? defaultFetch(input, init)
        : Promise.reject(new Error(`Unhandled request: ${url}`));
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = await within(step).findByLabelText("Preset Template");
    await waitFor(() => {
      expect((presetSelect as HTMLSelectElement).options.length).toBeGreaterThan(1);
    });
    fireEvent.change(presetSelect, {
      target: { value: "speckit-demo" },
    });

    const chip = (await within(step).findByText("Jira")).closest(
      "li",
    ) as HTMLElement;
    expect(chip.getAttribute("title")).toBe("Jira: from preset");
    expect(within(chip).queryByText("· from preset")).toBeNull();
    expect(
      within(chip).queryByRole("button", {
        name: "Remove Jira capability from Step 1",
      }),
    ).toBeNull();
    expect(
      within(chip).getByRole("button", {
        name: "Jira capability provenance",
      }),
    ).toBeTruthy();
    fireEvent.focus(
      within(chip).getByRole("button", {
        name: "Jira capability provenance",
      }),
    );
    expect(
      await within(chip).findByText(/Change the selected preset source/),
    ).toBeTruthy();
  });

  it("adds a custom capability token through the prompt", async () => {
    const promptSpy = vi
      .spyOn(window, "prompt")
      .mockImplementationOnce(() => "unity, qdrant");
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Author a custom capability." },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Add to Step 1" }));
    fireEvent.click(
      within(step).getByRole("menuitem", { name: "Custom capability…" }),
    );
    expect(promptSpy).toHaveBeenCalledTimes(1);

    expect(await within(step).findByText("unity")).toBeTruthy();
    expect(within(step).getByText("qdrant")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const payload = latestCreateRequest().payload as {
      requiredCapabilities?: string[];
    };
    expect(payload.requiredCapabilities).toEqual(
      expect.arrayContaining(["unity", "qdrant"]),
    );
    promptSpy.mockRestore();
  });

  it("submits auto skill step attachments without explicit skill type", async () => {
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Review the attached screenshot." },
    });
    const attachmentInput = within(step).getByLabelText(
      "Step 1 attachment file picker",
    );
    const file = new File(["fake image"], "wireframe.png", {
      type: "image/png",
    });
    fireEvent.change(attachmentInput, { target: { files: [file] } });

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: { task: { steps: Array<Record<string, unknown>> } };
    };
    expect(request.payload.task.steps[0]).toMatchObject({
      instructions: "Review the attached screenshot.",
      inputAttachments: [
        {
          artifactId: "art_01ACTIVEIMAGE00000000000",
          filename: "wireframe.png",
          contentType: "image/png",
          sizeBytes: file.size,
        },
      ],
    });
    expect(request.payload.task.steps[0]?.type).toBeUndefined();
    expect(request.payload.task.steps[0]?.skill).toBeUndefined();
  });

  it("loads trusted Jira transition statuses into submitted Tool inputs", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    fireEvent.change(within(step).getByLabelText("Instructions"), {
      target: { value: "Transition MM-576 through trusted Jira." },
    });
    selectStepType(step, "Tool");
    fireEvent.click(
      await within(step).findByRole("button", { name: /jira.transition_issue/ }),
    );
    fireEvent.change(within(step).getByLabelText("issueKey"), {
      target: { value: "MM-576" },
    });
    fireEvent.click(
      within(step).getByRole("button", { name: "Load Jira target statuses" }),
    );

    const statusSelect = await within(step).findByLabelText("Jira Target Status");
    const transitionCall = fetchSpy.mock.calls.find(
      ([url]) => String(url) === "/mcp/tools/call",
    );
    expect(JSON.parse(String(transitionCall?.[1]?.body))).toEqual({
      tool: "jira.get_transitions",
      arguments: { issueKey: "MM-576", expandFields: true },
    });
    fireEvent.change(statusSelect, { target: { value: "51" } });
    expect(
      (within(step).getByLabelText("transitionId") as HTMLInputElement).value,
    ).toBe("51");
    const addToStep = within(step).getByRole("button", {
      name: "Add to Step 1",
    });
    fireEvent.click(addToStep);
    fireEvent.click(within(step).getByRole("menuitem", { name: /^Jira/ }));

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const request = latestCreateRequest() as {
      payload: { task: { steps: Array<Record<string, unknown>> } };
    };
    expect(request.payload.task.steps[0]).toEqual({
      type: "tool",
      instructions: "Transition MM-576 through trusted Jira.",
      tool: {
        type: "tool",
        id: "jira.transition_issue",
        inputs: {
          issueKey: "MM-576",
          transitionId: "51",
        },
        requiredCapabilities: ["jira"],
      },
    });
    expect(request.payload.task.steps[0]?.["skill"]).toBeUndefined();
  });

  it("keeps manual Tool authoring available when trusted discovery fails", async () => {
    toolDiscoveryResponse = {
      ok: false,
      status: 503,
      text: async () => "Tool discovery unavailable",
    } as Response;

    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const step = (await screen.findByText("Step 1")).closest(
      "section",
    ) as HTMLElement;
    selectStepType(step, "Tool");

    expect(
      await within(step).findByText(
        "Trusted Tool discovery is unavailable. Manual Tool authoring remains available.",
      ),
    ).toBeTruthy();
    fireEvent.change(within(step).getByLabelText("Tool ID"), {
      target: { value: "jira.get_issue" },
    });
    expect((within(step).getByLabelText("Tool ID") as HTMLInputElement).value)
      .toBe("jira.get_issue");
  });
});

describe("Task Create runtime command previews", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: { worker: ["speckit-orchestrate"] },
            }),
          } as Response);
        }
        if (url === "/api/presets") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: [] }),
          } as Response);
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve({
            ok: true,
            json: async () => [],
          } as Response);
        }
        if (url.startsWith("/api/github/branches")) {
          return Promise.resolve(defaultBranchOptionsResponse());
        }
        if (url === "/api/executions") {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              workflowId: "mm:workflow-123",
              runId: "run-123",
              namespace: "moonmind",
              redirectPath: "/workflows/mm:workflow-123?source=temporal",
            }),
          } as Response);
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({}),
        } as Response);
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  it("suggests max as the effort level above xhigh", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    await screen.findByText("Step 1");
    const datalist = document.querySelector<HTMLDataListElement>(
      "#queue-effort-options",
    );
    expect(datalist).not.toBeNull();
    const efforts = Array.from(datalist?.querySelectorAll("option") ?? []).map(
      (option) => option.value,
    );
    expect(efforts.slice(0, 5)).toEqual(["low", "medium", "high", "xhigh", "max"]);
  });

  it("previews known runtime commands for objective and step instructions", async () => {
    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    const primaryStep = await screen.findByText("Step 1");
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "/review\nCheck this branch." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add Step" }));
    const secondStep = await screen.findByText("Step 2");
    fireEvent.change(
      within(secondStep.closest("section") as HTMLElement).getByLabelText(
        "Instructions",
      ),
      {
        target: { value: "/review\nCheck step scope." },
      },
    );

    expect(primaryStep).toBeTruthy();
    expect(screen.getAllByText("Runtime command: /review")).toHaveLength(2);
    expect(
      screen.getAllByText(
        "Ask the selected runtime to review the current task or code state.",
      ),
    ).toHaveLength(2);
  });

  it("warns when a remediation draft target run changed before submit", async () => {
    const draft = {
      source: "remediation",
      schemaVersion: 1,
      createdAt: new Date().toISOString(),
      target: {
        workflowId: "mm:remediation-target",
        runId: "run-original",
        title: "Failed workflow",
      },
      repository: "MoonLadderStudios/MoonMind",
      branch: "main",
      publishMode: "branch",
      instructions: "Repair the failed workflow.",
      runtime: { mode: "codex" },
      remediation: {
        target: {
          workflowId: "mm:remediation-target",
          runId: "run-original",
          source: "remediation",
        },
        mode: "snapshot_then_follow",
        authorityMode: "approval_gated",
        actionPolicyRef: "admin_healer_default",
        evidencePolicy: {
          includeStepLedger: true,
          includeCheckpointBranches: true,
          includeAdapterCaptures: true,
          allowLiveFollow: false,
        },
        checkpointBranchPolicy: {
          actionKind: "checkpoint_branch.create_from_remediation_context",
          runtimeContextPolicy: "fresh_agent_run",
        },
        trigger: { type: "manual" },
      },
    };
    window.sessionStorage.setItem(
      "moonmind.remediation-create-draft.stale-target",
      JSON.stringify(draft),
    );
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?intent=remediate&draftId=stale-target",
    );
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/executions\/mm%3Aremediation-target\?source=temporal$/, {
        workflowId: "mm:remediation-target",
        workflowType: "MoonMind.UserWorkflow",
        runId: "run-new",
      }],
      [/^\/api\/workflows\/skills/, { items: { worker: ["speckit-orchestrate"] } }],
      [/^\/api\/presets$/, { items: [] }],
      [/^\/api\/v1\/provider-profiles/, []],
    ]));

    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    expect(await screen.findByText("Remediation Draft")).toBeTruthy();
    // The launched agent has no live-follow or typed-action delivery path, so
    // Create offers no follow mode, authority, action policy or action toggles.
    for (const label of [
      "Remediation mode",
      "Authority",
      "Action policy",
      "Require approval for high-risk actions",
      "Hold target mutation lock",
      "Verify applied actions",
      "Create branch for corrected inputs",
      "Checkpoint work branch",
    ]) {
      expect(screen.queryByLabelText(label)).toBeNull();
    }
    expect(screen.queryByRole("option", { name: "Live follow" })).toBeNull();
    fireEvent.click(screen.getByLabelText("Diagnostics"));

    expect((screen.getByLabelText("Diagnostics") as HTMLInputElement).checked).toBe(false);
    expect(
      await screen.findByText(
        "Target workflow changed after this remediation draft was created. Open Remediate again before submitting.",
      ),
    ).toBeTruthy();
  });

  it("imports the complete remediation draft and keeps pinned identity separate from editable intent", async () => {
    const draft = {
      source: "remediation",
      schemaVersion: 1,
      createdAt: new Date().toISOString(),
      target: {
        workflowId: "mm:remediation-target",
        runId: "run-original",
        title: "Failed workflow",
        state: "failed",
        stepSelectors: [
          {
            logicalStepId: "test",
            checkpointRef: "artifact://checkpoint/test",
          },
        ],
      },
      repository: "MoonLadderStudios/MoonMind",
      branch: "main",
      startingBranch: "main",
      workBranch: "repair/mm-3623",
      publishMode: "pr",
      executionProfileRef: "execution-profile:codex",
      launchPolicyRef: "launch-policy:remediation",
      contextRetrieval: {
        initial: { collections: ["docs"], allowStale: false, required: true },
        followUp: {
          enabled: false,
          required: false,
          collections: [],
          budgetPreset: "balanced",
          topK: 8,
          maxContextTokens: 8192,
          maxQueries: 12,
          latencyMs: 5000,
          maxLifetimeSeconds: 900,
          overlayPolicy: "include",
          staleOverlayAllowed: false,
          fallbackAllowed: false,
        },
      },
      instructions: "Repair the failed workflow.",
      skill: "remediate-workflow",
      runtime: { mode: "omnigent" },
      remediation: {
        target: {
          workflowId: "mm:remediation-target",
          runId: "run-original",
          stepSelectors: [
            {
              logicalStepId: "test",
              checkpointRef: "artifact://checkpoint/test",
            },
          ],
        },
        mode: "snapshot_then_follow",
        authorityMode: "approval_gated",
        actionPolicyRef: "admin_healer_default",
        checkpointBranchPolicy: {
          actionKind: "checkpoint_branch.create_from_remediation_context",
          runtimeContextPolicy: "fresh_agent_run",
          gitWorkBranch: "repair/mm-3623",
        },
        trigger: { type: "manual" },
      },
    };
    window.sessionStorage.setItem(
      "moonmind.remediation-create-draft.complete",
      JSON.stringify(draft),
    );
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?intent=remediate&draftId=complete",
    );

    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    expect(await screen.findByText("Remediation Draft")).toBeTruthy();
    expect(screen.getByLabelText("Pinned target identity")).toBeTruthy();
    expect(
      screen.getByLabelText("Editable repair intent").textContent?.replace(/\s+/g, " "),
    ).toContain(
      "Instructions, Harness/Provider Profile selections, evidence, branches, and publication controls remain editable until submit.",
    );
    expect((screen.getByLabelText("Target workflow") as HTMLInputElement).readOnly).toBe(true);
    expect((screen.getByLabelText("Pinned run") as HTMLInputElement).readOnly).toBe(true);
    expect((screen.getByLabelText("Starting branch") as HTMLInputElement).value).toBe("main");
    expect((screen.getByLabelText("Checkpoint") as HTMLSelectElement).value).toBe("artifact://checkpoint/test");
    expect(screen.queryByLabelText("Checkpoint work branch")).toBeNull();
    expect((screen.getByLabelText("Publish Mode") as HTMLSelectElement).value).toBe("pr");
    expect((screen.getByLabelText("Step 1 skill") as HTMLInputElement).value).toBe(
      "remediate-workflow",
    );
    expect(
      window.sessionStorage.getItem(
        "moonmind.remediation-create-draft.complete",
      ),
    ).not.toBeNull();
  });

  it("keeps a remediation draft without a repository as a blank, save-only source", async () => {
    const draft = {
      source: "remediation",
      schemaVersion: 1,
      createdAt: new Date().toISOString(),
      target: {
        workflowId: "mm:remediation-target",
        runId: "run-original",
        title: "Failed workflow",
        state: "failed",
        stepSelectors: [
          {
            logicalStepId: "test",
            checkpointRef: "artifact://checkpoint/test",
          },
        ],
      },
      repository: "",
      branch: "main",
      startingBranch: "main",
      workBranch: "repair/mm-3623",
      publishMode: "none",
      executionProfileRef: "execution-profile:codex",
      launchPolicyRef: "launch-policy:remediation",
      contextRetrieval: {
        initial: { collections: ["docs"], allowStale: false, required: true },
        followUp: {
          enabled: false,
          required: false,
          collections: [],
          budgetPreset: "balanced",
          topK: 8,
          maxContextTokens: 8192,
          maxQueries: 12,
          latencyMs: 5000,
          maxLifetimeSeconds: 900,
          overlayPolicy: "include",
          staleOverlayAllowed: false,
          fallbackAllowed: false,
        },
      },
      instructions: "Repair the failed workflow.",
      runtime: { mode: "omnigent" },
      remediation: {
        target: {
          workflowId: "mm:remediation-target",
          runId: "run-original",
          stepSelectors: [
            {
              logicalStepId: "test",
              checkpointRef: "artifact://checkpoint/test",
            },
          ],
        },
        mode: "snapshot_then_follow",
        authorityMode: "approval_gated",
        actionPolicyRef: "admin_healer_default",
        checkpointBranchPolicy: {
          actionKind: "checkpoint_branch.create_from_remediation_context",
          runtimeContextPolicy: "fresh_agent_run",
          gitWorkBranch: "repair/mm-3623",
        },
        trigger: { type: "manual" },
      },
    };
    window.sessionStorage.setItem(
      "moonmind.remediation-create-draft.scratch",
      JSON.stringify(draft),
    );
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?intent=remediate&draftId=scratch",
    );

    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    expect(await screen.findByText("Remediation Draft")).toBeTruthy();
    expect((screen.getByLabelText("Repository") as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText("Publish Mode") as HTMLSelectElement).value).toBe("none");
  });

  it("reports a copied cross-tab remediation URL without importing content", async () => {
    window.localStorage.setItem(
      "moonmind.remediation-create-draft-presence.other-tab",
      JSON.stringify({ createdAt: new Date().toISOString() }),
    );
    window.history.pushState(
      {},
      "Task Create",
      "/workflows/new?intent=remediate&draftId=other-tab",
    );

    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    expect(
      (await screen.findAllByText(/belongs to another browser tab/i)).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText("Remediation Draft")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Discard draft reference" }),
    );
    expect(window.location.search).toBe("");
  });

  it("previews unknown valid slash commands as opaque pass-through", async () => {
    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "/foo\nUse provider behavior." },
    });

    expect(await screen.findByText("Runtime command: /foo")).toBeTruthy();
    expect(
      screen.getByText(
        "Pass-through runtime command. No local hint is available; provider behavior will decide it.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/does not pass through slash commands/i)).toBeNull();

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "/provider.command now\nUse provider behavior." },
    });

    expect(await screen.findByText("Runtime command: /provider.command")).toBeTruthy();
  });

  it("recomputes unsupported runtime warnings without mutating instructions", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "codex-default", account_label: "Codex Default", runtime_id: "codex_cli", is_default: true },
        { profile_id: "opencode-default", account_label: "OpenCode Default", runtime_id: "opencode" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    const instructions = await screen.findByLabelText("Instructions");
    fireEvent.change(instructions, {
      target: { value: "/review\nKeep this exact text." },
    });
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-default"));
    fireEvent.change(screen.getByLabelText("Harness"), {
      target: { value: "opencode" },
    });

    expect((instructions as HTMLTextAreaElement).value).toBe(
      "/review\nKeep this exact text.",
    );
    expect(await screen.findByText("Unsupported runtime command: /review")).toBeTruthy();
    expect(
      screen.getByText(
        "The selected Harness and Backend do not pass through slash commands. Choose a slash-command capable route or escape the slash for literal text.",
      ),
    ).toBeTruthy();
  });

  it("previews escaped and malformed slash text as literal without command markup", async () => {
    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    const instructions = await screen.findByLabelText("Instructions");
    fireEvent.change(instructions, {
      target: { value: "\\/review\nTreat as text." },
    });
    expect(await screen.findByText("Literal text: /review")).toBeTruthy();
    expect(screen.queryByText("Runtime command: /review")).toBeNull();

    fireEvent.change(instructions, {
      target: { value: " /review\nWhitespace means plain text." },
    });
    expect(screen.queryByText(/Runtime command:/)).toBeNull();
    expect(screen.queryByText(/Literal text:/)).toBeNull();

    fireEvent.change(instructions, {
      target: { value: "Please run /review inside the sentence." },
    });
    expect(screen.queryByText(/Runtime command:/)).toBeNull();

    fireEvent.change(instructions, {
      target: { value: "/src/app.ts is broken" },
    });
    expect(await screen.findByText("Literal slash text")).toBeTruthy();

    fireEvent.change(instructions, {
      target: { value: "/review!\nTreat as text." },
    });
    expect(await screen.findByText("Literal slash text")).toBeTruthy();
    expect(screen.queryByText("Runtime command: /review!")).toBeNull();

    fireEvent.change(instructions, {
      target: { value: "/ review\nTreat as text." },
    });
    expect(await screen.findByText("Literal slash text")).toBeTruthy();
    expect(screen.queryByText(/Runtime command:/)).toBeNull();
  });

  it("submits authored slash instructions without preview-only runtime command metadata", async () => {
    renderWithClient(<WorkflowStartPage payload={withRuntimeCommandPreview()} />);

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "/review\nCheck this branch." },
    });
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "MoonLadderStudios/MoonMind" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const executionCall = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    const request = JSON.parse(String(executionCall?.[1]?.body));

    expect(request.payload.task.instructions).toBe(
      "/review\nCheck this branch.",
    );
    expect(request.payload.task.runtimeCommand).toBeUndefined();
    expect(request.payload.task.steps?.[0]?.runtimeCommand).toBeUndefined();
  });
});

describe("resolveDefaultProviderProfileId", () => {
  const profiles = [
    { profile_id: "claude-anthropic", is_default: false, enabled: true },
    { profile_id: "codex", is_default: true, enabled: true },
  ];

  it("prefers the configured default ref over the is_default flag", () => {
    expect(
      resolveDefaultProviderProfileId(profiles, "claude-anthropic"),
    ).toBe("claude-anthropic");
  });

  it("preserves a missing configured Profile until explicitly replaced", () => {
    expect(
      resolveDefaultProviderProfileId(profiles, "missing-profile"),
    ).toBe("missing-profile");
  });

  it("falls back to is_default when the configured ref is blank", () => {
    expect(resolveDefaultProviderProfileId(profiles, "   ")).toBe("codex");
    expect(resolveDefaultProviderProfileId(profiles, null)).toBe("codex");
    expect(resolveDefaultProviderProfileId(profiles, undefined)).toBe("codex");
  });

  it("preserves the configured profile when disabled", () => {
    const disabled = [
      { profile_id: "claude-anthropic", is_default: false, enabled: false },
      { profile_id: "codex", is_default: true, enabled: true },
    ];
    expect(
      resolveDefaultProviderProfileId(disabled, "claude-anthropic"),
    ).toBe("claude-anthropic");
  });

  it("preserves an unavailable configured default instead of substituting another account", () => {
    const candidates = [
      {
        profile_id: "disabled-default",
        is_default: true,
        enabled: true,
        launch_ready: false,
        priority: 500,
      },
      {
        profile_id: "low-priority",
        is_default: false,
        enabled: true,
        launch_ready: true,
        priority: 10,
      },
      {
        profile_id: "high-priority",
        is_default: false,
        enabled: true,
        launch_ready: true,
        priority: 200,
      },
    ];
    expect(resolveDefaultProviderProfileId(candidates, "disabled-default")).toBe(
      "disabled-default",
    );
  });

  it("preserves an unavailable saved profile while editing unrelated fields", () => {
    expect(
      resolveLoadedProviderProfileId({
        profiles,
        providerProfile: "deleted-billing-profile",
        configuredDefaultRef: "codex",
        preserveUnavailableProfile: true,
      }),
    ).toBe("deleted-billing-profile");
  });

  it("selects the new runtime default after an explicit runtime switch clears the profile", () => {
    expect(
      resolveLoadedProviderProfileId({
        profiles,
        providerProfile: "",
        configuredDefaultRef: "codex",
        preserveUnavailableProfile: true,
      }),
    ).toBe("codex");
  });
});

describe("Task Create runtime switch layout stability", () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi
      .spyOn(window, "fetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (
          url ===
          "/api/v1/provider-profiles/profile%3Acodex-default/model-tiers:preview"
        ) {
          const request = JSON.parse(String(init?.body || "{}")) as {
            steps?: Array<{
              id: string;
              modelTier: number;
              tierFallback: string;
            }>;
          };
          const strictUnavailable = (request.steps || []).find(
            (step) => step.tierFallback === "strict" && step.modelTier > 2,
          );
          if (strictUnavailable) {
            return Promise.resolve({
              ok: false,
              text: async () =>
                JSON.stringify({
                  detail: {
                    code: "requested_model_tier_unavailable",
                    message: `Requested model tier ${strictUnavailable.modelTier} is unavailable; the selected profile defines 2 tiers.`,
                    requestedModelTier: strictUnavailable.modelTier,
                    configuredTierCount: 2,
                  },
                }),
            } as Response);
          }
          return Promise.resolve({
            ok: true,
            json: async () => ({
              profileId: "profile:codex-default",
              advisory: true,
              items: (request.steps || []).map((step) => ({
                stepId: step.id,
                requestedTier: step.modelTier,
                effectiveTier: step.modelTier > 2 ? 2 : step.modelTier,
                model: step.id.startsWith("step:")
                  ? "gpt-step-backend-preview"
                  : "gpt-backend-preview",
                effort: step.id.startsWith("step:") ? "medium" : "xhigh",
                fallbackReason:
                  step.modelTier > 2
                    ? "requested_tier_above_configured_range"
                    : null,
              })),
            }),
          } as Response);
        }
        if (url.startsWith("/api/v1/provider-profiles")) {
          return Promise.resolve({
            ok: true,
            json: async () => [
              {
                profile_id: "profile:codex-default",
                account_label: "Codex Default",
                is_default: true,
                default_model: null,
                default_effort: null,
                model_tiers: [
                  { label: "Plan", model: "gpt-plan", effort: "medium" },
                  { label: "Default", model: "gpt-profile-default", effort: "high" },
                ],
                default_model_tier: 2,
              },
              {
                profile_id: "profile:codex-secondary",
                account_label: "Codex Secondary",
                is_default: false,
              },
            ],
          } as Response);
        }
        if (url === "/api/executions") {
          return Promise.resolve({
            ok: true,
            json: async () => ({ workflowId: "mm:workflow-123" }),
          } as Response);
        }
        if (url.startsWith("/api/workflows/skills")) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ items: { worker: [] } }),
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
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [] }),
        } as Response);
      });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("loads the instance preset catalog without requesting person partitions", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/presets")).toBe(true);
    });
    expect(fetchSpy.mock.calls.some(([url]) => /\/api\/presets\?scope=/.test(String(url)))).toBe(false);
  });

  it("keeps Profile inventory and an explicit Profile recoverable when the Harness changes", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "profile:codex-default", account_label: "Codex Default", runtime_id: "codex_cli", is_default: true },
        { profile_id: "profile:codex-secondary", account_label: "Codex Secondary", runtime_id: "codex_cli" },
        { profile_id: "profile:claude-default", account_label: "Claude Default", runtime_id: "claude_code" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("profile:codex-default"));
    fireEvent.change(profile, { target: { value: "profile:codex-secondary" } });
    const requests = fetchSpy.mock.calls.filter(([url]) => String(url).startsWith("/api/v1/provider-profiles")).length;
    const harness = screen.getByLabelText("Harness") as HTMLSelectElement;
    expect(harness.closest("details")).toBeNull();
    fireEvent.change(harness, { target: { value: "claude_code" } });
    expect(profile.disabled).toBe(false);
    expect(profile.value).toBe("");
    expect(within(profile).getByRole("option", { name: /Claude Default/ })).toBeTruthy();
    expect(within(profile).queryByRole("option", { name: /Codex Secondary/ })).toBeNull();
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(harness, { target: { value: "codex_cli" } });
    expect(profile.value).toBe("profile:codex-secondary");
    expect(fetchSpy.mock.calls.filter(([url]) => String(url).startsWith("/api/v1/provider-profiles"))).toHaveLength(requests);
    expect(screen.queryByLabelText("Agent profile")).toBeNull();
  });

  it("submits the native runtime of the selected Profile when switching from Codex to Claude", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "native-codex", account_label: "Native Codex", runtime_id: "codex_cli", is_default: true },
        { profile_id: "native-claude", account_label: "Native Claude", runtime_id: "claude_code" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    const { queryClient } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("native-codex"));
    expect((screen.getByLabelText("Harness") as HTMLSelectElement).value).toBe("codex_cli");

    fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "claude_code" } });
    await waitFor(() => expect(profile.value).toBe("native-claude"));
    expect(document.querySelector("[data-backend-summary]")?.textContent).toBe("Backend: Direct Claude compatibility");
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: PROVIDER_PROFILE_EXECUTION_QUERY_KEY });
    });
    expect(profile.value).toBe("native-claude");
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Use the selected native Claude profile." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: "claude_code", profileId: "native-claude" });
    expect(request).not.toHaveProperty("agentProfile");
    expect(request.payload.requiredCapabilities).toEqual(["git", "gh"]);
  });

  it("restores a native Profile's own Backend after a Harness round trip", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "native-codex", account_label: "Native Codex", runtime_id: "codex_cli", is_default: true },
        { profile_id: "native-claude", account_label: "Native Claude", runtime_id: "claude_code" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("native-codex"));
    fireEvent.change(profile, { target: { value: "native-codex" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep the native Codex route." } });
    const harness = screen.getByLabelText("Harness") as HTMLSelectElement;
    fireEvent.change(harness, { target: { value: "claude_code" } });
    expect(profile.value).toBe("");
    fireEvent.change(harness, { target: { value: "codex_cli" } });
    expect(profile.value).toBe("native-codex");
    const start = screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement;
    await waitFor(() => expect(start.disabled).toBe(false));
    fireEvent.click(start);
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: "codex_cli", profileId: "native-codex" });
  });

  function configuredCodexInventory(fallback: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) {
    return (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.split("?")[0] === "/api/v1/provider-profiles") {
        return Promise.resolve({ ok: true, json: async () => [
          { profile_id: "codex-configured", account_label: "Codex Configured", runtime_id: "codex_cli", is_default: true,
            execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, providerProfileRef: "codex-configured", launchPolicyRef: null, defaultForRuntime: true, harnessId: "codex-native" } },
        ] } as Response);
      }
      if (url === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      if (url === "/api/omnigent/codex-catalog-readiness") {
        return Promise.resolve({ ok: true, json: async () => ({
          ...readyOmnigentCatalog,
          eligibleProviderProfiles: [{ profileId: "codex-configured", runtimeId: "codex_cli", providerId: "openai", label: "Codex Configured", busy: false }],
        }) } as Response);
      }
      return fallback(input, init);
    };
  }

  it("keeps a direct-only Profile across a Harness round trip", async () => {
    const fallback = configuredCodexInventory(fetchSpy.getMockImplementation()!);
    fetchSpy.mockImplementation(routeFetch([
      [(url) => url.split("?")[0] === "/api/v1/provider-profiles", [
        { profile_id: "codex-configured", account_label: "Codex Configured", runtime_id: "codex_cli", is_default: true },
        { profile_id: "native-claude", account_label: "Native Claude", runtime_id: "claude_code" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("codex-configured"));
    fireEvent.change(profile, { target: { value: "codex-configured" } });
    fireEvent.click(screen.getByLabelText("Advanced mode"));

    const harness = screen.getByLabelText("Harness") as HTMLSelectElement;
    fireEvent.change(harness, { target: { value: "claude_code" } });
    fireEvent.change(harness, { target: { value: "codex_cli" } });
    expect(profile.value).toBe("codex-configured");
    await waitFor(() => expect(document.querySelector("[data-backend-summary]")?.textContent).toContain("Direct Codex"));

    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep the chosen Direct Backend." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: "codex_cli", profileId: "codex-configured" });
  });

  it("does not offer Omnigent when the selected Harness's Omnigent target is disabled", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [(url) => url.split("?")[0] === "/api/v1/provider-profiles", () => [
        { profile_id: "claude-configured", account_label: "Claude Configured", runtime_id: "claude_code", is_default: true,
          execution_selection: { profileId: "team-claude", version: 1, digest: `sha256:${"b".repeat(64)}`, providerProfileRef: "claude-configured", launchPolicyRef: null, defaultForRuntime: true, harnessId: "claude-native" } },
      ]],
      [/^\/api\/omnigent\/agent-profiles$/, []],
    ], (_url, init, input) => fallback(input, init)));
    const catalog = mockDashboardConfig.system.runtimeTargetCatalog;
    const payload = {
      ...mockPayload,
      initialData: { dashboardConfig: {
        ...mockDashboardConfig,
        system: {
          ...mockDashboardConfig.system,
          runtimeTargetCatalog: {
            ...catalog,
            targets: [
              ...catalog.targets,
              { ...catalog.targets[0], targetId: "claude.generic-omnigent", label: "Claude Code via generic Omnigent",
                harnessId: "claude-native", rolloutState: "disabled", defaultEligible: false, explicitSelectionAllowed: false },
            ],
          },
        },
      } },
    } as BootPayload;
    renderWithClient(<WorkflowStartPage payload={payload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("claude-configured"));
    await waitFor(() => expect(document.querySelector("[data-runtime-unavailable]")?.textContent).toContain("No qualified target is available"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    const backend = screen.getByLabelText("Backend") as HTMLSelectElement;
    expect(Array.from(backend.options).map((option) => option.value)).not.toContain("omnigent");

    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Do not submit a disabled route." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(fetchSpy).not.toHaveBeenCalledWith("/api/executions", expect.anything());

    fireEvent.change(backend, { target: { value: "claude_code" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: "claude_code", profileId: "claude-configured" });
  });

  it("keeps an exact shared Profile on Omnigent through Advanced toggles", async () => {
    fetchSpy.mockImplementation(configuredCodexInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const harness = await screen.findByLabelText("Harness") as HTMLSelectElement;
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    expect(harness.value).toBe("codex_cli");
    await waitFor(() => expect(document.querySelector("[data-backend-summary]")).toBeNull());
    expect(screen.queryByLabelText("Backend")).toBeNull();

    for (let toggle = 0; toggle < 4; toggle += 1) {
      fireEvent.click(screen.getByLabelText("Advanced mode"));
      expect(screen.queryByLabelText("Backend")).toBeNull();
      expect(document.querySelector("[data-backend-summary]")).toBeNull();
    }

    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep the nondefault Backend." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.targetRuntime).toBe("omnigent");
    expect(request.payload.task.runtime).toMatchObject({ mode: "omnigent", profileId: "codex-configured" });
  });

  it("omits the Backend selector when the Harness has one supported Backend", async () => {
    fetchSpy.mockImplementation(configuredCodexInventory(fetchSpy.getMockImplementation()!));
    const payload = {
      ...mockPayload,
      initialData: { dashboardConfig: {
        ...mockDashboardConfig,
        system: {
          ...mockDashboardConfig.system,
          defaultAgentRuntime: "omnigent",
          runtimeTargetCatalog: {
            ...mockDashboardConfig.system.runtimeTargetCatalog,
            targets: mockDashboardConfig.system.runtimeTargetCatalog.targets.filter((target) => target.pathClass !== "direct_compatibility"),
          },
        },
      } },
    } as BootPayload;
    renderWithClient(<WorkflowStartPage payload={payload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(document.querySelector("[data-backend-summary]")).toBeNull();
  });

  it.each(["codex", "claude"])("submits a Profile's %s runtime for API validation despite a stale boot catalog", async (runtimeId) => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, () => [
        { profile_id: "selected-profile", runtime_id: runtimeId, is_default: true },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("selected-profile"));
    await waitFor(() => expect((screen.getByLabelText("Harness") as HTMLSelectElement).value).toBe(runtimeId));
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Preserve the selected Profile's runtime intent." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: runtimeId, profileId: "selected-profile" });
    expect(request.payload.requiredCapabilities).toEqual(["git", "gh"]);
  });

  it.each(["omnigent", "codex_cli"])("submits a %s step Backend without deriving host capability claims", async (runtimeId) => {
    fetchSpy.mockImplementation(mixedRouteInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Validate the step runtime at API admission." } });
    fireEvent.change(await screen.findByLabelText("Provider Profile"), { target: { value: "codex-native-only" } });
    const stepProfile = runtimeId === "omnigent" ? "codex-configured" : "codex-native-only";
    fireEvent.change(await screen.findByLabelText("Step 1 Provider Profile"), { target: { value: stepProfile } });
    if (runtimeId === "omnigent") {
      fireEvent.change(await screen.findByLabelText("Step 1 Backend"), { target: { value: runtimeId } });
    }

    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime.mode).toBe("codex_cli");
    expect(request.payload.task.steps[0].runtime.profileId).toBe(stepProfile);
    expect(request.payload.task.steps[0].runtime.mode).toBe(runtimeId === "omnigent" ? runtimeId : undefined);
    expect(request.payload.requiredCapabilities).toEqual(["git", "gh"]);
  });

  function mixedRouteInventory(fallback: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) {
    return (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).split("?")[0] === "/api/v1/provider-profiles") {
        return Promise.resolve({ ok: true, json: async () => [
          { profile_id: "codex-configured", account_label: "Codex Configured", runtime_id: "codex_cli", is_default: true,
            execution_selection: { profileId: "team-codex", version: 1, digest: `sha256:${"a".repeat(64)}`, providerProfileRef: "codex-configured", launchPolicyRef: null, defaultForRuntime: true, harnessId: "codex-native" } },
          { profile_id: "codex-native-only", account_label: "Codex Native Only", runtime_id: "codex_cli" },
          { profile_id: "claude-native-only", account_label: "Claude Native Only", runtime_id: "claude_code" },
        ] } as Response);
      }
      if (String(input) === "/api/omnigent/agent-profiles") {
        return Promise.resolve({ ok: true, json: async () => readyAgentProfiles } as Response);
      }
      return configuredCodexInventory(fallback)(input, init);
    };
  }

  it("retains Direct when independent step accounts still need its adapter", async () => {
    fetchSpy.mockImplementation(mixedRouteInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    fireEvent.change(await screen.findByLabelText("Step 1 Provider Profile"), { target: { value: "codex-native-only" } });
    const backend = await screen.findByLabelText("Backend") as HTMLSelectElement;
    expect(Array.from(backend.options).map((option) => option.value)).toEqual(["omnigent", "codex_cli"]);
    fireEvent.change(backend, { target: { value: "codex_cli" } });
    expect((screen.getByLabelText("Step 1 Provider Profile") as HTMLSelectElement).value).toBe("codex-native-only");
  });

  it("keeps an independently configured step Profile on its own shared route", async () => {
    const fallback = configuredCodexInventory(fetchSpy.getMockImplementation()!);
    fetchSpy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await fallback(input, init);
      if (String(input).split("?")[0] !== "/api/v1/provider-profiles") return response;
      const profiles = await response.json();
      return { ok: true, json: async () => [profiles[0], {
        ...profiles[0], profile_id: "independent-codex", account_label: "Independent Codex", is_default: false,
        execution_selection: { ...profiles[0].execution_selection, providerProfileRef: "independent-codex" },
      }] } as Response;
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(screen.getByLabelText("Step 1 Provider Profile"), { target: { value: "independent-codex" } });
    await waitFor(() => expect(screen.queryByLabelText("Backend")).toBeNull());
    expect(screen.queryByLabelText("Step 1 Backend")).toBeNull();
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Use the selected step account." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.runtime).toMatchObject({ mode: "omnigent", profileId: "codex-configured" });
    expect(request.payload.task.steps[0].runtime.profileId).toBe("independent-codex");
  });

  function configuredModelInventory(fallback: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) {
    const configured = configuredCodexInventory(fallback);
    return async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/v1/provider-profiles/codex-configured/model-tiers:preview") {
        const request = JSON.parse(String(init?.body || "{}")) as {
          steps: Array<{ id: string; modelTier?: number; model?: string | null; effort?: string | null }>;
        };
        return { ok: true, json: async () => ({ items: request.steps.map((step) => ({
          stepId: step.id,
          model: "model" in step ? step.model || "runtime-model" : step.modelTier === 1 ? "root-model" : "default-model",
          effort: "effort" in step ? step.effort || "runtime-effort" : step.modelTier === 1 ? "medium" : "high",
          modelSource: "task_override",
          effortSource: "task_override",
        })) }) } as Response;
      }
      if (String(input).split("?")[0] === "/api/v1/provider-profiles") {
        const response = await configured(input, init);
        const profiles = await response.json();
        return { ok: true, json: async () => profiles.map((profile: object) => ({
          ...profile,
          model_tiers: [
            { model: "root-model", effort: "medium" },
            { model: "default-model", effort: "high" },
          ],
          default_model_tier: 2,
        })) } as Response;
      }
      return configured(input, init);
    };
  }

  it.each([
    ["Model", "step-model", { model: "step-model", effort: "medium" }],
    ["Effort", "high", { model: "root-model", effort: "high" }],
    ["Effort", "", { model: "root-model", effort: null }],
    ["Tier", "2", { modelTier: 2 }],
  ])("keeps independent step %s value %s on its shared plan", async (field, value, authored) => {
    fetchSpy.mockImplementation(configuredModelInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Tier"), { target: { value: "1" } });
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(await screen.findByLabelText(`Step 1 ${field}`), { target: { value } });
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(screen.queryByLabelText("Step 1 Backend")).toBeNull();
    expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured");
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect(screen.queryByLabelText("Backend")).toBeNull();
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep distinct step model authority." } });
    await waitFor(() => expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const task = JSON.parse(String(call?.[1]?.body)).payload.task;
    expect(task.runtime).toMatchObject({ mode: "omnigent", profileId: "codex-configured", modelTier: 1 });
    expect(task.steps[0].runtime).toMatchObject(authored);
    expect(task.runtime.executionConfiguration).toMatchObject({ profileId: "team-codex", version: 1 });
    expect(task.runtime).not.toHaveProperty("agentProfile");
  });

  it.each(["Tier", "Model", "Effort"])("keeps a Profile-default equivalent step %s on the shared route", async (field) => {
    fetchSpy.mockImplementation(configuredModelInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    const value = { Tier: "2", Model: "default-model", Effort: "high" }[field];
    const other = { Tier: "1", Model: "another-model", Effort: "low" }[field];
    fireEvent.change(screen.getByLabelText(`Step 1 ${field}`), { target: { value: other } });
    fireEvent.change(screen.getByLabelText(`Step 1 ${field}`), { target: { value } });
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(screen.queryByLabelText("Step 1 Backend")).toBeNull();
    expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured");
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Keep equivalent Profile defaults shared." } });
    await waitFor(() => expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const task = JSON.parse(String(call?.[1]?.body)).payload.task;
    expect(task.runtime).toMatchObject({ mode: "omnigent", profileId: "codex-configured" });
    expect(task.steps[0].runtime).toMatchObject(field === "Tier" ? { modelTier: 2 } : { model: "default-model", effort: "high" });
  });

  it("keeps an explicitly equal step model pair on the shared route", async () => {
    fetchSpy.mockImplementation(configuredModelInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Model"), { target: { value: "root-model" } });
    fireEvent.change(screen.getByLabelText("Workflow Effort"), { target: { value: "medium" } });
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(screen.getByLabelText("Step 1 Effort"), { target: { value: "high" } });
    fireEvent.change(screen.getByLabelText("Step 1 Effort"), { target: { value: "medium" } });
    await waitFor(() => expect(screen.queryByLabelText("Backend")).toBeNull());
    expect(screen.queryByLabelText("Step 1 Backend")).toBeNull();
    expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured");
    expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe("root-model");
    expect((screen.getByLabelText("Step 1 Effort") as HTMLInputElement).value).toBe("medium");
  });

  it("offers step Backends from the selected step Profile, not other accounts of its Harness", async () => {
    fetchSpy.mockImplementation(mixedRouteInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    await waitFor(() => expect(screen.queryByLabelText("Backend")).toBeNull());
    fireEvent.change(await screen.findByLabelText("Step 1 Provider Profile"), { target: { value: "codex-native-only" } });
    const stepBackend = await screen.findByLabelText("Step 1 Backend") as HTMLSelectElement;
    expect(Array.from(stepBackend.options).map((option) => option.textContent)).toEqual([
      "Inherit workflow Backend",
      "Direct Codex compatibility",
    ]);
  });

  it("shows a step Profile's sole Backend when the inherited workflow Backend cannot serve it", async () => {
    fetchSpy.mockImplementation(mixedRouteInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Run this step on Claude." } });
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    await waitFor(() => expect(screen.queryByLabelText("Backend")).toBeNull());
    fireEvent.change(await screen.findByLabelText("Step 1 Provider Profile"), { target: { value: "claude-native-only" } });
    const stepBackend = await screen.findByLabelText("Step 1 Backend") as HTMLSelectElement;
    expect(Array.from(stepBackend.options).map((option) => option.value)).toEqual(["", "claude_code"]);
    expect(screen.getByText(/The workflow Backend cannot serve this step's Provider Profile/)).toBeTruthy();
    fireEvent.change(stepBackend, { target: { value: "claude_code" } });
    expect(screen.queryByText(/The workflow Backend cannot serve this step's Provider Profile/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.steps[0].runtime).toMatchObject({ mode: "claude_code", profileId: "claude-native-only" });
  });

  it("GH5235 warns inline about a blocked new-work default until a profile is explicitly chosen", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "disabled-default", runtime_id: "codex_cli", enabled: false },
        { profile_id: "healthy-choice", runtime_id: "codex_cli", enabled: true },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={{ ...mockPayload, initialData: { dashboardConfig: {
      ...mockDashboardConfig, system: { ...mockDashboardConfig.system, providerProfiles: { defaultProfileRef: "disabled-default" } },
    } } }} />);
    const link = await screen.findByRole("link", { name: "Fix the default" });
    expect(link.getAttribute("href")).toBe("/settings/providers-secrets#new-work-defaults");
    expect(link.closest("p")?.textContent).toContain("New work defaults to disabled-default, which is disabled.");
    expect(link.closest('[aria-label="Dashboard notifications"]')).toBeNull();
    fireEvent.change(screen.getByLabelText("Provider Profile"), { target: { value: "healthy-choice" } });
    await waitFor(() => expect(screen.queryByRole("link", { name: "Fix the default" })).toBeNull());
  });

  it("GH5235 removes the blocked-default warning after an explicit Harness choice", async () => {
    renderWithClient(<WorkflowStartPage payload={{ ...mockPayload, initialData: { dashboardConfig: {
      ...mockDashboardConfig, system: { ...mockDashboardConfig.system, providerProfiles: { defaultProfileRef: "missing-default" } },
    } } }} />);
    await screen.findByRole("link", { name: "Fix the default" });
    fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "claude_code" } });
    await waitFor(() => expect(screen.queryByRole("link", { name: "Fix the default" })).toBeNull());
  });

  it("scopes the configured default Profile to a deliberately chosen Harness", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "native-codex", account_label: "Native Codex", runtime_id: "codex_cli" },
        { profile_id: "native-claude", account_label: "Native Claude", runtime_id: "claude_code" },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    const payload = {
      ...mockPayload,
      initialData: { dashboardConfig: {
        ...mockDashboardConfig,
        system: {
          ...mockDashboardConfig.system,
          providerProfiles: { ...mockDashboardConfig.system.providerProfiles, defaultProfileRef: "native-codex" },
        },
      } },
    } as BootPayload;
    renderWithClient(<WorkflowStartPage payload={payload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("native-codex"));
    fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "claude_code" } });
    await waitFor(() => expect(profile.value).toBe("native-claude"));
    expect(screen.queryByText(/Choose a Claude Code Provider Profile/)).toBeNull();
  });

  it("keeps steps inherited until a step Provider Profile is explicitly chosen", async () => {
    fetchSpy.mockImplementation(configuredCodexInventory(fetchSpy.getMockImplementation()!));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Inherit the workflow selection." } });
    await waitFor(() => expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe("codex-configured"));
    await waitFor(() => expect(screen.queryByLabelText("Backend")).toBeNull());
    const stepProfile = await screen.findByLabelText("Step 1 Provider Profile") as HTMLSelectElement;
    expect(stepProfile.value).toBe("");
    expect(within(stepProfile).getByRole("group", { name: "Codex CLI" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith("/api/executions", expect.objectContaining({ method: "POST" })));
    const request = JSON.parse(String(fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions")?.[1]?.body));
    expect(request.payload.task.steps?.[0]?.runtime).toBeUndefined();
    expect(request.payload.task.runtime).toMatchObject({ mode: "omnigent", profileId: "codex-configured" });
  });

  it("surfaces authoritative capability admission errors from the API", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/executions" && init?.method === "POST") {
        return Promise.resolve({ ok: false, status: 409, text: async () => JSON.stringify({
          detail: { message: "required capabilities unknown: ['custom-tool']" },
        }) } as Response);
      }
      return fallback(input, init);
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Check capability admission." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    expect(await screen.findByText(/required capabilities unknown/)).toBeTruthy();
    expect(navigateTo).not.toHaveBeenCalled();
  });

  it("preserves a direct-only Profile route after inventory refetch", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    let inventoryVersion = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).split("?")[0] === "/api/v1/provider-profiles") {
        inventoryVersion += 1;
        return Promise.resolve({ ok: true, json: async () => [
          { profile_id: "runtime-profile", account_label: `Profile ${inventoryVersion}`, runtime_id: "codex_cli", is_default: true,
          },
        ] } as Response);
      }
      return fallback(input, init);
    });
    const { queryClient } = renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    await waitFor(() => expect(profile.value).toBe("runtime-profile"));
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: PROVIDER_PROFILE_EXECUTION_QUERY_KEY });
    });
    expect(inventoryVersion).toBe(2);
    expect(profile.value).toBe("runtime-profile");
    expect(screen.queryByLabelText("Backend")).toBeNull();
    expect(document.querySelector("[data-backend-summary]")?.textContent).toContain("Direct Codex");
  });

  it("keeps a Profile configuration error blocking instead of silently selecting its native runtime", async () => {
    const fallback = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/v1\/provider-profiles/, [
        { profile_id: "native-codex", account_label: "Native Codex", runtime_id: "codex_cli", is_default: true },
        { profile_id: "pinned-claude", account_label: "Pinned Claude", runtime_id: "claude_code",
          execution_selection_error: { message: "The pinned execution configuration is incompatible with this Profile." },
        },
      ]],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const profile = await screen.findByLabelText("Provider Profile") as HTMLSelectElement;
    // The select can show its first option before Profile routing has settled.
    // Start the Harness switch from the committed native Codex route.
    await waitFor(() => {
      expect(profile.value).toBe("native-codex");
      expect(document.querySelector("[data-backend-summary]")?.textContent).toContain("Direct Codex");
    });
    fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "claude_code" } });
    await waitFor(() => expect(profile.value).toBe("pinned-claude"));
    expect(await screen.findByText(/cannot be submitted: The pinned execution configuration is incompatible/)).toBeTruthy();
    // The broken Profile does not route to its native direct runtime after
    // asynchronous Profile selection and Backend reconciliation complete.
    await waitFor(() => expect(document.querySelector("[data-backend-summary]")).toBeNull());
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Do not bypass the pinned configuration." } });
    expect((screen.getByRole("button", { name: "Start Workflow" }) as HTMLButtonElement).disabled).toBe(true);
    expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(false);
  });

  it("omits task effort when the selected provider profile defines a default effort", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    const providerProfileSelect = (await screen.findByLabelText(
      "Provider Profile",
    )) as HTMLSelectElement;
    await waitFor(() => {
      expect(providerProfileSelect.value).toBe("profile:codex-default");
    });

    fireEvent.change(await screen.findByLabelText("Instructions"), {
      target: { value: "Run the profile default effort task." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/api/executions",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const executionCall = fetchSpy.mock.calls
      .filter(([url]) => String(url) === "/api/executions")
      .at(-1);
    const request = JSON.parse(String(executionCall?.[1]?.body));

    expect(request.payload.task.runtime).toMatchObject({
      mode: "codex_cli",
      profileId: "profile:codex-default",
    });
    expect(request.payload.task.runtime).not.toHaveProperty("modelTier");
    expect(request.payload.task.runtime).not.toHaveProperty("tierFallback");
    expect(request.payload.task.runtime).not.toHaveProperty("model");
    expect(request.payload.task.runtime).not.toHaveProperty("effort");
  });

  it("#4636 previews default Tier 2 while leaving selection omitted on submit", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe("gpt-profile-default");
    expect(screen.queryByLabelText("Tier fallback")).toBeNull();
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Keep the profile default dynamic." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const runtime = JSON.parse(String(call?.[1]?.body)).payload.task.runtime;
    expect(runtime).not.toHaveProperty("modelTier");
    expect(runtime).not.toHaveProperty("model");
    expect(runtime).not.toHaveProperty("effort");
  });

  it("#4636 submits configured tiers without fallback or concrete overrides", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Tier"), { target: { value: "1" } });
    expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe("gpt-plan");
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    fireEvent.change(screen.getByLabelText("Step 1 Tier"), { target: { value: "2" } });
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Keep numbered policy." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const task = JSON.parse(String(call?.[1]?.body)).payload.task;
    expect(task.runtime).toMatchObject({modelTier: 1});
    for (const key of ["model", "effort", "tierFallback"]) expect(task.runtime).not.toHaveProperty(key);
    expect(task.steps[0].runtime).toEqual({ modelTier: 2 });
    expect(screen.queryByLabelText("Tier fallback")).toBeNull();
    expect(screen.queryByLabelText("Step 1 Tier fallback")).toBeNull();
  });

  it("#4636 replaces inherited Custom at the step and resets without pinning the preview", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Model"), { target: { value: "" } });
    fireEvent.click(screen.getByLabelText("Advanced mode"));
    expect((screen.getByLabelText("Step 1 Tier") as HTMLSelectElement).value).toBe("custom");
    fireEvent.change(screen.getByLabelText("Step 1 Effort"), { target: { value: "" } });
    expect((screen.getByLabelText("Step 1 Model") as HTMLInputElement).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Use workflow settings" }));
    expect(screen.queryByRole("button", { name: "Use workflow settings" })).toBeNull();
    expect((screen.getByLabelText("Step 1 Effort") as HTMLInputElement).value).toBe("high");
    fireEvent.change(screen.getByLabelText("Step 1 Tier"), { target: { value: "1" } });
    expect((screen.getByLabelText("Step 1 Model") as HTMLInputElement).value).toBe("gpt-plan");
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "Preserve workflow Custom and explicit step policy." } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const task = JSON.parse(String(call?.[1]?.body)).payload.task;
    expect(task.runtime).toMatchObject({ model: null, effort: "high" });
    expect(task.runtime).not.toHaveProperty("modelTier");
    expect(task.steps[0].runtime).toEqual({ modelTier: 1 });
  });

  it.each(presetSelectionFixtures)("#4636 restores expanded $name selection before saving a preset", async (scenario) => {
    const fallback = fetchSpy.getMockImplementation()!;
    const runtime = { ...scenario.selection, ...(Object.keys(scenario.parameters).length ? { parameters: scenario.parameters } : {}) };
    const detail = { slug: "saved-selection", title: "Saved selection", description: "Saved model intent", inputs: [] };
    fetchSpy.mockImplementation(routeFetch([
      [/^\/api\/presets$/, () => ({ items: [detail] })],
      [/^\/api\/presets\/saved-selection:expand$/, () => ({
        steps: [{ id: "saved-work", type: "skill", instructions: "Restored selection", skill: { id: "auto", args: {}, runtime }, ...(Object.keys(runtime).length ? { runtime } : {}) }],
        appliedTemplate: { slug: detail.slug, stepIds: ["saved-work"] }, capabilities: [], warnings: [],
      })],
      [/^\/api\/presets\/saved-selection$/, detail],
    ], (_url, init, input) => fallback(input, init)));
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Tier"), { target: { value: "1" } });
    const step = screen.getByText("Step 1").closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const preset = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(Array.from(preset.options).some((option) => option.value === "saved-selection")).toBe(true));
    fireEvent.change(preset, { target: { value: "saved-selection" } });
    await waitFor(() => expect((within(step).getByRole("button", { name: "Expand" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(within(step).getByRole("button", { name: "Expand" }));
    await waitFor(() => expect((screen.getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe("Restored selection"));
    const advancedMode = screen.getByLabelText("Advanced mode") as HTMLInputElement;
    if (!advancedMode.checked) fireEvent.click(advancedMode);
    const expectedTier = scenario.name === "omitted" ? "1" : scenario.event === "saved" ? "saved" : scenario.name === "tier" ? "2" : "custom";
    expect((screen.getByLabelText("Step 1 Tier") as HTMLSelectElement).value).toBe(expectedTier);
    fireEvent.click(within(screen.getByLabelText("Preset Management")).getByRole("button", { name: "Save preset" }));
    const dialog = await screen.findByRole("dialog", { name: "Save preset" });
    fireEvent.change(within(dialog).getByLabelText("Preset Name"), { target: { value: scenario.request.title } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm save preset" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/presets/save-from-workflow")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/presets/save-from-workflow");
    const savedRuntime = JSON.parse(String(call?.[1]?.body)).steps[0].skill?.runtime;
    expect(savedRuntime).toEqual(Object.keys(runtime).length ? runtime : undefined);
  });

  it.each(presetSelectionFixtures)("#4636 saves presets with $name authored step intent", async (scenario) => {
    const savedStep = scenario.request.steps[0]!;
    if (scenario.event === "saved") {
      const fallback = fetchSpy.getMockImplementation()!;
      fetchSpy.mockImplementation(routeFetch([
        [/^\/api\/executions\/mm%3Apreset-selection/, () => ({
          workflowId: "mm:preset-selection",
          workflowType: "MoonMind.UserWorkflow",
          state: "completed",
          targetRuntime: "codex_cli",
          inputParameters: {
            targetRuntime: "codex_cli",
            task: {
              instructions: savedStep.instructions,
              runtime: { mode: "codex_cli", profileId: "profile:codex-default" },
              steps: [{
                id: "saved-step",
                instructions: savedStep.instructions,
                runtime: { ...scenario.selection, parameters: scenario.parameters },
              }],
            },
          },
          actions: { canEditForRerun: true, canRerun: true },
        })],
      ], (_url, init, input) => fallback(input, init)));
      window.history.pushState({}, "Edit", "/workflows/new?rerunExecutionId=mm%3Apreset-selection&mode=edit");
    }
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const instructions = await screen.findByLabelText("Instructions") as HTMLTextAreaElement;
    if (scenario.event === "saved") {
      await waitFor(() => expect(instructions.value).toBe(savedStep.instructions));
    } else {
      await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
      fireEvent.click(screen.getByLabelText("Advanced mode"));
      if (scenario.event === "tier") {
        fireEvent.change(screen.getByLabelText("Step 1 Tier"), { target: { value: "2" } });
      } else if (scenario.event.startsWith("clear-")) {
        fireEvent.change(screen.getByLabelText("Step 1 Model"), { target: { value: "" } });
        if (scenario.event === "clear-both") {
          fireEvent.change(screen.getByLabelText("Step 1 Effort"), { target: { value: "" } });
        }
      }
    }
    fireEvent.change(instructions, { target: { value: savedStep.instructions } });
    fireEvent.click(within(screen.getByLabelText("Preset Management")).getByRole("button", { name: "Save preset" }));
    const dialog = await screen.findByRole("dialog", { name: "Save preset" });
    fireEvent.change(within(dialog).getByLabelText("Preset Name"), { target: { value: scenario.request.title } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm save preset" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/presets/save-from-workflow")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/presets/save-from-workflow");
    // The backend integration test consumes exactly this production-emitted
    // contract, including explicit nulls and the absence of preview values.
    expect(JSON.parse(String(call?.[1]?.body))).toEqual(scenario.request);
  });

  it("#4636 clears model into Custom and preserves effort through profile changes and submission", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("2"));
    fireEvent.change(screen.getByLabelText("Workflow Model"), { target: { value: "" } });
    expect((screen.getByLabelText("Workflow Tier") as HTMLSelectElement).value).toBe("custom");
    expect((screen.getByLabelText("Workflow Effort") as HTMLInputElement).value).toBe("high");
    fireEvent.change(screen.getByLabelText("Provider Profile"), { target: { value: "profile:codex-secondary" } });
    fireEvent.change(await screen.findByLabelText("Instructions"), { target: { value: "Keep Custom defaults." } });
    expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([url]) => String(url) === "/api/executions")).toBe(true));
    const call = fetchSpy.mock.calls.find(([url]) => String(url) === "/api/executions");
    const task = JSON.parse(String(call?.[1]?.body)).payload.task;
    expect(task.runtime).toMatchObject({ model: null, effort: "high", profileId: "profile:codex-secondary" });
    expect(task.runtime).not.toHaveProperty("modelTier");
  });

  it("preserves the displayed profile pair until explicitly edited", async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);

    await waitFor(() => {
      expect((screen.getByLabelText("Provider Profile") as HTMLSelectElement).value).toBe(
        "profile:codex-default",
      );
      expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe(
        "gpt-profile-default",
      );
      expect((screen.getByLabelText("Workflow Effort") as HTMLInputElement).value).toBe(
        "high",
      );
    });

    fireEvent.change(screen.getByLabelText("Workflow Model"), {
      target: { value: "gpt-manual" },
    });
    fireEvent.change(screen.getByLabelText("Workflow Effort"), {
      target: { value: "xhigh" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Trigger an unrelated form render." },
    });

    await waitFor(() => {
      expect((screen.getByLabelText("Workflow Model") as HTMLInputElement).value).toBe(
        "gpt-manual",
      );
      expect((screen.getByLabelText("Workflow Effort") as HTMLInputElement).value).toBe(
        "xhigh",
      );
    });
  });
});

describe("MM-936/MM-941 capability registry and chip computation", () => {
  function requireChip(
    chips: ReturnType<typeof buildCapabilityChips>,
    token: string,
  ) {
    const chip = chips.find((entry) => entry.token === token);
    if (!chip) {
      throw new Error(`expected a capability chip for ${token}`);
    }
    return chip;
  }

  it("describes known capability tokens in the frontend catalog", () => {
    for (const token of ["git", "gh", "jira", "docker", "codex_cli"]) {
      const entry = CAPABILITY_CATALOG[token];
      if (!entry) {
        throw new Error(`expected a catalog entry for ${token}`);
      }
      expect(entry.token).toBe(token);
      expect(entry.label.length).toBeGreaterThan(0);
      expect(entry.shortLabel.length).toBeGreaterThan(0);
      expect(entry.description.length).toBeGreaterThan(0);
      expect(entry.icon.length).toBeGreaterThan(0);
      expect(["Code", "Integrations", "Runtime"]).toContain(entry.group);
    }
  });

  it("marks explicit-only capabilities removable and labels them from the catalog", () => {
    const chips = buildCapabilityChips({ explicit: ["gh"] });
    expect(chips).toHaveLength(1);
    const chip = requireChip(chips, "gh");
    expect(chip.label).toBe("GitHub CLI / PRs");
    expect(chip.removable).toBe(true);
    expect(chip.sources).toEqual([
      {
        token: "gh",
        sourceKind: "explicit",
        sourceLabel: "added to this step",
        removable: true,
      },
    ]);
    expect(capabilityChipProvenanceLabel(chip)).toBeNull();
    expect(chip.readiness).toMatchObject({
      state: "requested",
      label: "Requested capability",
      sourceLabels: ["added to this step"],
      grantsAccess: false,
    });
  });

  it("keeps derived capabilities non-removable with provenance", () => {
    const chips = buildCapabilityChips({
      skill: ["git", "codex_cli"],
      tool: ["gh"],
      generatedTool: ["docker"],
      preset: ["jira"],
      publish: ["gh"],
      template: ["unity"],
    });
    expect(requireChip(chips, "git").removable).toBe(false);
    expect(capabilityChipProvenanceLabel(requireChip(chips, "git"))).toBe(
      "from skill",
    );
    expect(capabilityChipProvenanceLabel(requireChip(chips, "gh"))).toBe(
      "from tool",
    );
    expect(capabilityChipProvenanceLabel(requireChip(chips, "docker"))).toBe(
      "from tool",
    );
    expect(capabilityChipProvenanceLabel(requireChip(chips, "jira"))).toBe(
      "from preset",
    );
    expect(capabilityChipProvenanceLabel(requireChip(chips, "codex_cli"))).toBe(
      "from skill",
    );
    expect(requireChip(chips, "gh").readiness.sourceLabels).toEqual([
      "from tool",
      "from publish mode",
    ]);
    expect(capabilityChipProvenanceLabel(requireChip(chips, "unity"))).toBe(
      "from template",
    );
  });

  it("represents derived capability readiness without granting access", () => {
    const chips = buildCapabilityChips({
      skill: ["git"],
      generatedTool: ["git"],
      publish: ["gh"],
    });
    const gitChip = requireChip(chips, "git");
    expect(gitChip.readiness).toEqual({
      state: "required_before_launch",
      label: "Required before launch",
      description:
        "This derived capability is required by step configuration before launch. The chip records the requirement; it does not grant access by itself.",
      sourceLabels: ["from skill", "from tool"],
      grantsAccess: false,
    });

    const ghChip = requireChip(chips, "gh");
    expect(ghChip.readiness).toMatchObject({
      state: "required_before_launch",
      sourceLabels: ["from publish mode"],
      grantsAccess: false,
    });
  });

  it("treats a capability with both explicit and derived sources as non-removable", () => {
    const chips = buildCapabilityChips({ explicit: ["git"], skill: ["git"] });
    expect(chips).toHaveLength(1);
    const chip = requireChip(chips, "git");
    expect(chip.removable).toBe(false);
    expect(chip.sources.map((source) => source.sourceKind)).toEqual([
      "explicit",
      "skill",
    ]);
    // The UI must not silently drop a backend-required capability even when the
    // user also added it explicitly.
    expect(capabilityChipProvenanceLabel(chip)).toBe("from skill");
    expect(chip.readiness).toMatchObject({
      state: "required_before_launch",
      sourceLabels: ["from skill"],
      grantsAccess: false,
    });
  });

  it("normalizes and de-duplicates tokens while preserving first-seen order", () => {
    const chips = buildCapabilityChips({
      explicit: [" GIT ", "jira", "git"],
      skill: ["JIRA"],
    });
    expect(chips.map((chip) => chip.token)).toEqual(["git", "jira"]);
    // jira is contributed explicitly first, then by the skill -> non-removable.
    expect(requireChip(chips, "jira").removable).toBe(false);
  });

  it("synthesizes catalog entries for unknown custom tokens", () => {
    const chips = buildCapabilityChips({ explicit: ["qdrant"] });
    const chip = requireChip(chips, "qdrant");
    expect(chip.label).toBe("qdrant");
    expect(chip.removable).toBe(true);
  });
});

describe('removed target drafts (#4644)', () => {
  let fetchSpy: MockInstance;
  let savedExecution: Parameters<typeof buildTemporalSubmissionDraftFromExecution>[0];
  beforeEach(() => {
    window.history.pushState({}, 'Edit', '/workflows/new?rerunExecutionId=mm%3Aold-cloud&mode=edit');
    fetchSpy = vi.spyOn(window, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      const data = url.startsWith('/api/executions/mm%3Aold-cloud') ? {
        workflowId: 'mm:old-cloud', workflowType: 'MoonMind.UserWorkflow', state: 'completed', actions: { canEditForRerun: true, canRerun: true },
        inputParameters: { workflow: {
          instructions: 'Preserve the original task',
          runtime: { mode: 'codex_cloud', model: 'saved-model', effort: 'high' },
          publish: { mode: 'none' },
          steps: [{ id: 'cloud-step', type: 'skill', instructions: 'Preserve the Cloud step', skill: { id: 'auto', args: {} }, runtime: { mode: 'codex_cloud' } }, { id: 'retained-step', type: 'skill', instructions: 'Keep the supported step', skill: { id: 'auto', args: {} }, runtime: { mode: 'codex_cli' } }],
        } },
      } : url.startsWith('/api/v1/provider-profiles') ? [] : url.startsWith('/api/skills') ? { items: { worker: [] } } : { items: [] };
      if (url.startsWith('/api/executions/mm%3Aold-cloud')) savedExecution = data as typeof savedExecution;
      return Promise.resolve({ ok: true, json: async () => data } as Response);
    });
  });
  afterEach(() => { fetchSpy.mockRestore(); cleanup(); });
  it.each(['jules', 'jules_api'])('treats a retired %s selection like Cloud when restoring a saved workflow', async (retiredRuntime) => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await originalFetch(input, init);
      if (!String(input).startsWith('/api/executions/mm%3Aold-cloud')) return response;
      const execution = await response.json();
      execution.inputParameters.workflow.runtime.mode = retiredRuntime;
      execution.inputParameters.workflow.steps[0].runtime.mode = retiredRuntime;
      return { ...response, json: async () => execution } as Response;
    });
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getAllByLabelText('Instructions')[0] as HTMLTextAreaElement).value).toBe('Preserve the Cloud step'));
    expect((screen.getByLabelText('Harness') as HTMLSelectElement).value).toBe('');
    expect(screen.getAllByText(new RegExp(`unsupported Harness ${retiredRuntime}\\b`, 'i')).length).toBeGreaterThan(0);
    expect((screen.getByLabelText('Workflow Model') as HTMLInputElement).value).toBe('saved-model');
    expect((screen.getAllByLabelText('Instructions')[1] as HTMLTextAreaElement).value).toBe('Keep the supported step');
  });

  it('preserves a restored task and requires explicit replacement without recreating a choice', async () => {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    await waitFor(() => expect((screen.getAllByLabelText('Instructions')[0] as HTMLTextAreaElement).value).toBe('Preserve the Cloud step'));
    expect(buildTemporalSubmissionDraftFromExecution(savedExecution, {}).taskInstructions).toContain('Preserve the original task');
    expect((screen.getByLabelText('Workflow Model') as HTMLInputElement).value).toBe('saved-model');
    expect((screen.getByLabelText('Workflow Effort') as HTMLInputElement).value).toBe('high');
    const runtime = screen.getByLabelText('Harness') as HTMLSelectElement;
    expect(Array.from(runtime.options).map((option) => option.value)).not.toContain('codex_cloud');
    expect(runtime.value).toBe('');
    expect(screen.getAllByText(/unsupported Harness codex_cloud/i).length).toBeGreaterThan(0);
    expect((screen.getAllByLabelText('Instructions')[0] as HTMLTextAreaElement).value).toBe('Preserve the Cloud step');
    expect((screen.getAllByLabelText('Instructions')[1] as HTMLTextAreaElement).value).toBe('Keep the supported step');
    fireEvent.submit(document.querySelector('#queue-submit-form')!);
    expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST' || init?.method === 'PATCH')).toBe(false);
    fireEvent.change(runtime, { target: { value: 'codex_cli' } });
    expect(runtime.value).toBe('codex_cli');
    expect((screen.getAllByLabelText('Instructions')[0] as HTMLTextAreaElement).value).toBe('Preserve the Cloud step');
    expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST' || init?.method === 'PATCH')).toBe(false);
  });
  it('keeps a Backend replacement control for a restored Backend the catalog no longer allows', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      const data = url.startsWith('/api/executions/mm%3Aold-cloud') ? {
        workflowId: 'mm:old-cloud', workflowType: 'MoonMind.UserWorkflow', state: 'completed', actions: { canEditForRerun: true, canRerun: true },
        inputParameters: { workflow: {
          instructions: 'Keep the saved Profile',
          runtime: { mode: 'codex_cli', profileId: 'codex-configured' },
          publish: { mode: 'none' },
        } },
      } : url.startsWith('/api/v1/provider-profiles') ? [
        { profile_id: 'codex-configured', account_label: 'Codex Configured', runtime_id: 'codex_cli', is_default: true,
          execution_selection: { profileId: 'team-codex', version: 1, digest: `sha256:${'a'.repeat(64)}`, providerProfileRef: 'codex-configured', launchPolicyRef: null, defaultForRuntime: true, harnessId: 'codex-native' } },
      ] : url.startsWith('/api/skills') ? { items: { worker: [] } } : { items: [] };
      return Promise.resolve({ ok: true, json: async () => data } as Response);
    });
    const catalog = mockDashboardConfig.system.runtimeTargetCatalog;
    const payload = {
      ...mockPayload,
      initialData: { dashboardConfig: {
        ...mockDashboardConfig,
        system: {
          ...mockDashboardConfig.system,
          runtimeTargetCatalog: {
            ...catalog,
            targets: catalog.targets.map((target) => target.targetId === 'codex.direct' ? { ...target, explicitSelectionAllowed: false, rolloutState: 'disabled' } : target),
          },
        },
      } },
    } as BootPayload;
    renderWithClient(<WorkflowStartPage payload={payload} />);
    await waitFor(() => expect((screen.getByLabelText('Provider Profile') as HTMLSelectElement).value).toBe('codex-configured'));
    expect((screen.getByLabelText('Harness') as HTMLSelectElement).value).toBe('codex_cli');
    expect(screen.getAllByText(/No qualified target is available/).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByLabelText('Advanced mode'));
    const backend = screen.getByLabelText('Backend') as HTMLSelectElement;
    expect(backend.value).toBe('');
    fireEvent.change(backend, { target: { value: 'omnigent' } });
    expect(backend.value).toBe('omnigent');
    expect(screen.queryByText(/No qualified target is available/)).toBeNull();
    expect((screen.getByLabelText('Provider Profile') as HTMLSelectElement).value).toBe('codex-configured');
  });
});

describe("MoonLadderStudios/MoonMind#5623 existing Tool and Skill steps", () => {
  let fetchSpy: MockInstance;
  const toolSource = {
    kind: "preset-derived",
    presetSlug: "lookup-preset",
    presetDigest: "digest-lookup",
    includePath: ["lookup-preset"],
    originalStepId: "lookup",
  };
  const skillSource = { ...toolSource, originalStepId: "summarize" };
  const stepAttachment = {
    artifactId: "art_01TOOLSTEPATTACHMENT00000",
    filename: "context.png",
    contentType: "image/png",
    sizeBytes: 12,
  };
  const generatedLookupTool = {
    type: "tool",
    id: "demo.lookup",
    inputs: { query: "alpha" },
    requiredCapabilities: ["demo"],
    sideEffectPolicy: "read_only",
  };

  function savedWorkflow(
    workflowId: string,
    steps: Array<Record<string, unknown>>,
  ): Record<string, unknown> {
    return {
      workflowId,
      runId: "recorded-run",
      workflowType: "MoonMind.UserWorkflow",
      state: "completed",
      targetRuntime: "codex_cli",
      repository: "MoonLadderStudios/MoonMind",
      branch: "main",
      publishMode: "none",
      inputParameters: {
        targetRuntime: "codex_cli",
        repository: "MoonLadderStudios/MoonMind",
        branch: "main",
        workflow: {
          instructions: "Look up and summarize the record.",
          runtime: { mode: "codex_cli" },
          publish: { mode: "none" },
          steps,
        },
      },
      actions: { canEditForRerun: true, canRerun: true },
    };
  }

  const mixedSteps = [
    {
      id: "tpl:lookup-preset:1:01",
      title: "Look up record",
      type: "tool",
      repositoryOperation: "read",
      instructions: "Look up alpha.",
      tool: { type: "tool", id: "demo.lookup", inputs: { query: "alpha" } },
      inputAttachments: [stepAttachment],
      source: toolSource,
    },
    {
      id: "tpl:lookup-preset:1:02",
      title: "Summarize record",
      type: "skill",
      instructions: "Summarize alpha.",
      skill: {
        id: "demo.summarize",
        inputs: { topic: "Authored topic", notes: "keep" },
      },
      source: skillSource,
    },
  ];

  beforeEach(() => {
    window.history.pushState({}, "Task Create", "/workflows/new");
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.mocked(navigateTo).mockReset();
    fetchSpy = vi.spyOn(window, "fetch").mockImplementation(routeFetch([
      [/^\/mcp\/tools$/, {
        tools: [{
          name: "demo.lookup",
          description: "Look up a record.",
          inputSchema: {
            type: "object",
            required: ["query"],
            properties: { query: { type: "string", title: "Query" } },
          },
        }],
      }],
      [/^\/api\/workflows\/skills/, {
        items: { worker: ["demo.summarize"] },
        legacyItems: [{
          id: "demo.summarize",
          description: "Summarize a record.",
          contractDigest: "sha256:summarize-contract",
          inputSchema: {
            type: "object",
            required: ["topic"],
            properties: { topic: { type: "string", title: "Topic" } },
          },
          defaults: { topic: "Default topic" },
        }],
      }],
      [/^\/api\/github\/branches/, { items: [], defaultBranch: "main", error: null }],
      [/^\/api\/presets$/, {
        items: [{
          slug: "lookup-preset",
          title: "Lookup Preset",
          description: "Look up a record.",
          inputs: [],
        }],
      }],
      [/^\/api\/presets\/lookup-preset$/, {
        slug: "lookup-preset",
        title: "Lookup Preset",
        description: "Look up a record.",
        inputs: [],
      }],
      [/^\/api\/presets\/lookup-preset:expand$/, {
        steps: [{
          id: "tpl:lookup-preset:1:01",
          title: "Look up record",
          instructions: "Look up alpha.",
          repositoryOperation: "read",
          tool: generatedLookupTool,
          source: toolSource,
        }],
        appliedTemplate: {
          slug: "lookup-preset",
          stepIds: ["tpl:lookup-preset:1:01"],
        },
        capabilities: ["demo"],
      }],
      [/^\/api\/v1\/provider-profiles/, [{
        profile_id: "profile:codex-default",
        account_label: "Codex Default",
        is_default: true,
      }]],
      [/^\/api\/executions\?/, { items: [] }],
      [/^\/api\/executions\/mm%3Amixed-tool-skill\?source=temporal$/,
        savedWorkflow("mm:mixed-tool-skill", mixedSteps)],
      [/^\/api\/executions\/mm%3Aretired-definitions\?source=temporal$/,
        savedWorkflow("mm:retired-definitions", [
          {
            id: "retired-tool",
            title: "Retired tool",
            type: "tool",
            instructions: "Run the retired tool.",
            tool: { type: "tool", id: "retired.tool", inputs: { keep: "tool-value" } },
          },
          {
            id: "retired-skill",
            title: "Retired skill",
            type: "skill",
            instructions: "Run the retired skill.",
            skill: { id: "retired.skill", inputs: { keep: "skill-value" } },
          },
        ])],
      [/^\/api\/executions\/[^/]+\/update$/, { execution: { workflowId: "mm:updated" } }],
      [/^\/api\/executions$/, { workflowId: "mm:workflow-5623" }],
    ], (url) => ({ ok: false, status: 404, text: async () => `Unhandled fetch ${url}` })));
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function createRequests(): Array<Record<string, unknown>> {
    return fetchSpy.mock.calls
      .filter(([url, init]) => String(url) === "/api/executions" && init?.method === "POST")
      .map(([, init]) => JSON.parse(String(init?.body || "{}")) as Record<string, unknown>);
  }

  function latestCreateSteps(): Array<Record<string, unknown>> {
    const request = createRequests().at(-1) as {
      payload?: { task?: { steps?: Array<Record<string, unknown>> } };
    };
    return request?.payload?.task?.steps || [];
  }

  async function applyLookupPreset(): Promise<HTMLElement> {
    renderWithClient(<WorkflowStartPage payload={mockPayload} />);
    const step = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    selectStepType(step, "Preset");
    const presetSelect = within(step).getByLabelText("Preset Template") as HTMLSelectElement;
    await waitFor(() => expect(presetSelect.options.length).toBeGreaterThan(1));
    fireEvent.change(presetSelect, { target: { value: "lookup-preset" } });
    fireEvent.click(await within(step).findByRole("button", { name: "Expand" }));
    expect(await screen.findByDisplayValue("Look up alpha.")).toBeTruthy();
    return (await screen.findByText("Step 1")).closest("section") as HTMLElement;
  }

  async function openSavedWorkflowForEdit(workflowId: string) {
    window.history.pushState(
      {},
      "Task Edit",
      `/workflows/new?rerunExecutionId=${encodeURIComponent(workflowId)}&mode=edit`,
    );
    renderWithClient(<WorkflowStartPage payload={withAttachmentPolicy()} />);
    expect(await screen.findByRole("heading", { name: "Edit Workflow" })).toBeTruthy();
  }

  function latestUpdateSteps(workflowId: string): Array<Record<string, unknown>> {
    const call = fetchSpy.mock.calls
      .filter(([url]) => String(url) === `/api/executions/${encodeURIComponent(workflowId)}/update`)
      .at(-1);
    const request = JSON.parse(String(call?.[1]?.body || "{}")) as {
      parametersPatch?: { workflow?: { steps?: Array<Record<string, unknown>> } };
    };
    return request.parametersPatch?.workflow?.steps || [];
  }

  it("submits edited inputs of an applied preset Tool step with its binding and provenance", async () => {
    const step = await applyLookupPreset();
    const query = (await within(step).findByLabelText("Query")) as HTMLInputElement;
    expect(query.value).toBe("alpha");

    fireEvent.change(query, { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    await waitFor(() => expect(createRequests()).toHaveLength(1));
    expect(latestCreateSteps()[0]).toEqual({
      id: "tpl:lookup-preset:1:01",
      title: "Look up record",
      type: "tool",
      repositoryOperation: "read",
      instructions: "Look up alpha.",
      tool: { ...generatedLookupTool, inputs: { query: "beta" } },
      source: toolSource,
    });
  });

  it("validates a cleared required input on an applied preset Tool step before submitting", async () => {
    const step = await applyLookupPreset();
    fireEvent.change(await within(step).findByLabelText("Query"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start Workflow" }));

    expect((await screen.findAllByText("Query is required.")).length).toBeGreaterThan(0);
    expect(createRequests()).toHaveLength(0);
  });

  it("resubmits a mixed Tool and Skill workflow with ids, inputs, attachments, and provenance", async () => {
    await openSavedWorkflowForEdit("mm:mixed-tool-skill");
    const toolStep = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    const skillStep = (await screen.findByText("Step 2")).closest("section") as HTMLElement;
    expect((within(toolStep).getByLabelText("Tool ID") as HTMLInputElement).value).toBe("demo.lookup");
    expect(((await within(toolStep).findByLabelText("Query")) as HTMLInputElement).value).toBe("alpha");
    expect(((await within(skillStep).findByLabelText("Topic")) as HTMLInputElement).value).toBe("Authored topic");

    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => expect(latestUpdateSteps("mm:mixed-tool-skill")).toHaveLength(2));
    const [submittedTool, submittedSkill] = latestUpdateSteps("mm:mixed-tool-skill");
    expect(submittedTool).toMatchObject({
      id: "tpl:lookup-preset:1:01",
      title: "Look up record",
      type: "tool",
      repositoryOperation: "read",
      instructions: "Look up alpha.",
      tool: { type: "tool", id: "demo.lookup", inputs: { query: "alpha" } },
      inputAttachments: [stepAttachment],
      source: toolSource,
    });
    expect(submittedTool?.["skill"]).toBeUndefined();
    expect(submittedSkill).toMatchObject({
      id: "tpl:lookup-preset:1:02",
      title: "Summarize record",
      type: "skill",
      instructions: "Summarize alpha.",
      source: skillSource,
    });
    expect((submittedSkill?.["skill"] as { id?: string; inputs?: unknown })).toMatchObject({
      id: "demo.summarize",
      inputs: { topic: "Authored topic", notes: "keep" },
    });
  });

  async function reconstructedSkillArgs(): Promise<{
    skillStep: HTMLElement;
    skillArgs: HTMLTextAreaElement;
  }> {
    await openSavedWorkflowForEdit("mm:mixed-tool-skill");
    const skillStep = (await screen.findByText("Step 2")).closest("section") as HTMLElement;
    await within(skillStep).findByLabelText("Topic");
    const advanced = screen.getByLabelText("Advanced mode") as HTMLInputElement;
    if (!advanced.checked) fireEvent.click(advanced);
    const skillArgs = within(skillStep).getByLabelText(
      "Step 2 Skill Args (optional JSON object)",
    ) as HTMLTextAreaElement;
    return { skillStep, skillArgs };
  }

  it("submits Skill Args JSON edits made after a Skill step is reconstructed", async () => {
    const { skillStep, skillArgs } = await reconstructedSkillArgs();
    expect(JSON.parse(skillArgs.value)).toEqual({ topic: "Authored topic", notes: "keep" });

    fireEvent.change(skillArgs, {
      target: { value: '{"topic":"Edited in JSON","notes":"keep"}' },
    });
    expect((within(skillStep).getByLabelText("Topic") as HTMLInputElement).value).toBe(
      "Edited in JSON",
    );
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => expect(latestUpdateSteps("mm:mixed-tool-skill")).toHaveLength(2));
    expect(latestUpdateSteps("mm:mixed-tool-skill")[1]?.["skill"]).toMatchObject({
      id: "demo.summarize",
      inputs: { topic: "Edited in JSON", notes: "keep" },
    });
  });

  it("keeps a reconstructed Skill field edit when its Skill Args JSON is edited later", async () => {
    const { skillStep, skillArgs } = await reconstructedSkillArgs();
    fireEvent.change(within(skillStep).getByLabelText("Topic"), {
      target: { value: "Edited in field" },
    });
    const shownArgs = JSON.parse(skillArgs.value) as Record<string, unknown>;
    expect(shownArgs).toEqual({ topic: "Edited in field", notes: "keep" });

    fireEvent.change(skillArgs, {
      target: { value: JSON.stringify({ ...shownArgs, notes: "edited note" }) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => expect(latestUpdateSteps("mm:mixed-tool-skill")).toHaveLength(2));
    expect(latestUpdateSteps("mm:mixed-tool-skill")[1]?.["skill"]).toMatchObject({
      id: "demo.summarize",
      inputs: { topic: "Edited in field", notes: "edited note" },
    });
  });

  it("detaches reconstructed step provenance when its instructions are edited", async () => {
    await openSavedWorkflowForEdit("mm:mixed-tool-skill");
    const skillStep = (await screen.findByText("Step 2")).closest("section") as HTMLElement;
    fireEvent.change(within(skillStep).getByLabelText("Instructions"), {
      target: { value: "Summarize alpha in one line." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));

    await waitFor(() => expect(latestUpdateSteps("mm:mixed-tool-skill")).toHaveLength(2));
    const [submittedTool, submittedSkill] = latestUpdateSteps("mm:mixed-tool-skill");
    expect(submittedTool?.["source"]).toEqual(toolSource);
    expect(submittedSkill?.["source"]).toEqual({ ...skillSource, kind: "detached" });
  });

  it("explains unavailable Skill and Tool definitions without switching the saved steps", async () => {
    await openSavedWorkflowForEdit("mm:retired-definitions");
    const toolStep = (await screen.findByText("Step 1")).closest("section") as HTMLElement;
    const skillStep = (await screen.findByText("Step 2")).closest("section") as HTMLElement;

    expect((await within(toolStep).findByTestId("tool-definition-unavailable-0")).textContent).toContain(
      "Tool retired.tool is not in trusted Tool discovery",
    );
    expect((await within(skillStep).findByTestId("skill-definition-unavailable-1")).textContent).toContain(
      "Skill retired.skill is not in the current Skill catalog",
    );
    expect((within(toolStep).getByLabelText("Tool ID") as HTMLInputElement).value).toBe("retired.tool");
    expect(within(toolStep).getByDisplayValue(/"keep": "tool-value"/)).toBeTruthy();
    expect((within(skillStep).getByRole("combobox", { name: /skill/i }) as HTMLInputElement).value).toBe("retired.skill");

    fireEvent.click(screen.getByRole("button", { name: "Run edited workflow" }));
    await waitFor(() => expect(latestUpdateSteps("mm:retired-definitions")).toHaveLength(2));
    const [submittedTool, submittedSkill] = latestUpdateSteps("mm:retired-definitions");
    expect(submittedTool).toMatchObject({
      type: "tool",
      tool: { id: "retired.tool", inputs: { keep: "tool-value" } },
    });
    expect(submittedSkill).toMatchObject({
      type: "skill",
      skill: { id: "retired.skill", inputs: { keep: "skill-value" } },
    });
  });
});
