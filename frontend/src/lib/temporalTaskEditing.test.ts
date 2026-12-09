import { describe, expect, it } from "vitest";

import {
  buildTemporalSubmissionDraftFromExecution,
  resolveTaskSubmitPageMode,
} from "./temporalTaskEditing";

describe("MoonLadderStudios/MoonMind#3452 Omnigent draft round-trip", () => {
  it("preserves canonical execution target and launch policy refs", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:omnigent-edit",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "omnigent",
      inputParameters: {
        targetRuntime: "omnigent",
        profileId: "codex-oauth-team",
        agentProfile: {
          profileId: "team-codex",
          version: 3,
        },
        omnigent: {
          executionTargetRef: "omnigent-codex-default",
          launchPolicyRef: "omnigent-codex-on-demand-v1",
        },
        workflow: {
          instructions: "Implement the requested change.",
          runtime: { mode: "omnigent", profileId: "codex-oauth-team" },
        },
      },
    });

    expect(draft).toMatchObject({
      runtime: "omnigent",
      providerProfile: "codex-oauth-team",
      agentProfile: {
        profileId: "team-codex",
        version: 3,
      },
      omnigentExecutionTargetRef: "omnigent-codex-default",
      omnigentLaunchPolicyRef: "omnigent-codex-on-demand-v1",
    });
  });

  it("reconstructs immutable agent-profile identity from the trusted snapshot", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:omnigent-rerun",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "omnigent",
      inputParameters: {
        agentProfileSnapshot: {
          profileId: "managed-bootstrap",
          version: 4,
        },
        omnigent: {
          executionTargetRef: "omnigent-codex-default",
          launchPolicyRef: "on-demand-v4",
        },
        workflow: {
          instructions: "Rerun the historical selection.",
          runtime: { mode: "omnigent" },
        },
      },
    });

    expect(draft.agentProfile).toEqual({
      profileId: "managed-bootstrap",
      version: 4,
    });
  });

  it.each([
    ["edit-for-rerun", { workflow: { runtime: { mode: "omnigent", profileId: "oauth-history", model: "gpt-history", effort: "high" } }, omnigent: { executionTargetRef: "target-history", launchPolicyRef: "policy-history" } }],
    ["rerun", { draft: { runtime: "omnigent", providerProfile: "oauth-history", omnigentExecutionTargetRef: "target-history", omnigentLaunchPolicyRef: "policy-history", model: "gpt-history", effort: "high" } }],
    ["comparison", { workflow: { runtime: { mode: "omnigent", profileId: "oauth-history", model: "gpt-history", effort: "high" } }, omnigent: { executionTargetRef: "target-history", launchPolicyRef: "policy-history" } }],
  ])("preserves the unavailable historical selection for %s reconstruction", (_mode, artifactInput) => {
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:omnigent-history",
        workflowType: "MoonMind.UserWorkflow",
        targetRuntime: "omnigent",
        inputParameters: { workflow: { instructions: "Inspect historical selection." } },
      },
      artifactInput,
    );

    expect(draft).toMatchObject({
      runtime: "omnigent",
      providerProfile: "oauth-history",
      omnigentExecutionTargetRef: "target-history",
      omnigentLaunchPolicyRef: "policy-history",
      model: "gpt-history",
      effort: "high",
    });
  });
});

describe("buildTemporalSubmissionDraftFromExecution runtime command metadata", () => {
  const objectiveRuntimeCommand = {
    kind: "slash_command",
    sourcePath: "objective.instructions",
    command: "review",
    rawCommand: "/review",
    args: "",
    instructionBody: "Check the branch.",
    detectionStatus: "detected",
    hintStatus: "hinted",
    recognitionMode: "hinted_runtime_passthrough",
    targetRuntime: "codex_cli",
    hintCatalogVersion: "2026-05-13",
    detectionPhase: "submit",
  };

  it("reconstructs objective and step runtime command metadata for preview restoration", () => {
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:slash-preview",
        workflowType: "MoonMind.UserWorkflow",
        targetRuntime: "codex_cli",
        inputParameters: {
          workflow: {
            instructions: "/review\nCheck the branch.",
            runtime: { mode: "codex_cli" },
          },
        },
      },
      {
        workflow: {
          instructions: "/review\nCheck the branch.",
          runtimeCommand: {
            kind: "slash_command",
            sourcePath: "objective.instructions",
            command: "review",
            rawCommand: "/review",
            detectionStatus: "detected",
            recognitionMode: "hinted_runtime_passthrough",
          },
          steps: [
            {
              id: "step-review",
              instructions: "/simplify\nKeep the patch small.",
              runtimeCommand: {
                kind: "slash_command",
                sourcePath: "steps[0].instructions",
                targetStepId: "step-review",
                command: "simplify",
                rawCommand: "/simplify",
                detectionStatus: "detected",
                recognitionMode: "hinted_runtime_passthrough",
              },
            },
          ],
        },
      },
    );

    expect(draft.runtimeCommand).toMatchObject({
      command: "review",
      rawCommand: "/review",
      sourcePath: "objective.instructions",
    });
    expect(draft.steps[0]?.runtimeCommand).toMatchObject({
      command: "simplify",
      rawCommand: "/simplify",
      targetStepId: "step-review",
    });
  });

  it("restores top-level snapshot runtimeCommand metadata with authored instructions", () => {
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:slash-top-level",
        workflowType: "MoonMind.UserWorkflow",
        targetRuntime: "codex_cli",
        inputParameters: {
          workflow: {
            instructions: "Inline workflow should not win.",
            runtime: { mode: "codex_cli" },
          },
        },
      },
      {
        snapshotVersion: 1,
        draft: {
          taskShape: "skill_only",
          instructions: "/review\nCheck the branch.",
          runtime: "codex_cli",
          runtimeCommand: objectiveRuntimeCommand,
          steps: [
            {
              id: "step-review",
              instructions: "/simplify\nKeep the patch small.",
              runtimeCommand: {
                kind: "slash_command",
                sourcePath: "steps[0].instructions",
                targetStepId: "step-review",
                command: "simplify",
                rawCommand: "/simplify",
                targetRuntime: "codex_cli",
                hintCatalogVersion: "2026-05-13",
              },
            },
          ],
        },
      },
    );

    expect(draft.taskInstructions).toBe(
      "/review\nCheck the branch.\n\n/simplify\nKeep the patch small.",
    );
    expect(draft.runtimeCommand).toMatchObject({
      command: "review",
      sourcePath: "objective.instructions",
      hintCatalogVersion: "2026-05-13",
    });
    expect(draft.steps[0]?.runtimeCommand).toMatchObject({
      command: "simplify",
      targetStepId: "step-review",
    });
  });

  it("preserves historical slash instructions when runtimeCommand metadata is absent", () => {
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:slash-legacy",
        workflowType: "MoonMind.UserWorkflow",
        targetRuntime: "codex_cli",
        inputParameters: {
          workflow: {
            instructions: "Inline workflow should not replace history.",
            runtime: { mode: "codex_cli" },
          },
        },
      },
      {
        snapshotVersion: 1,
        draft: {
          taskShape: "skill_only",
          instructions: "/future-command\nUse provider behavior.",
          runtime: "codex_cli",
        },
      },
    );

    expect(draft.taskInstructions).toBe(
      "/future-command\nUse provider behavior.",
    );
    expect(draft.runtimeCommand).toBeUndefined();
  });

  it("combines task and step instructions when both are present", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:combined-instructions",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Review the overall branch.",
          steps: [
            {
              id: "step-1",
              instructions: "Check the runtime command audit trail.",
            },
          ],
        },
      },
    });

    expect(draft.taskInstructions).toBe(
      "Review the overall branch.\n\nCheck the runtime command audit trail.",
    );
  });

  it("preserves MM-786 per-step runtime model and effort metadata", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:step-runtime",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Coordinate portable steps.",
          runtime: { mode: "codex_cli", model: "gpt-5.4", effort: "medium" },
          steps: [
            {
              id: "step-cheap",
              instructions: "Run this step cheaply.",
              runtime: {
                mode: "claude_code",
                model: "claude-haiku-test",
                effort: "low",
              },
            },
          ],
        },
      },
    });

    expect(draft.steps[0]?.runtime).toEqual({
      mode: "claude_code",
      model: "claude-haiku-test",
      effort: "low",
    });
  });

  it("preserves GitHub orchestration metadata from saved workflow steps", () => {
    const githubOrchestration = {
      task: {
        repository: "MoonLadderStudios/MoonMind",
        runtime: { mode: "codex_cli" },
        publish: {
          mode: "pr",
          mergeAutomation: { enabled: true },
        },
      },
    };
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:github-orchestration-edit",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Create downstream GitHub issue workflows.",
          steps: [
            {
              id: "create-github-workflows",
              instructions: "Queue one workflow per issue.",
              githubOrchestration,
            },
          ],
        },
      },
    });

    expect(draft.steps[0]?.githubOrchestration).toEqual(githubOrchestration);
  });

  it("reconstructs canonical workflow steps from execution parameters", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:canonical-workflow",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Run Jira Implement for MM-901.",
          runtime: { mode: "codex_cli", model: "gpt-5.4" },
          appliedStepTemplates: [
            {
              slug: "jira-implement",
              stepIds: [
                "tpl:jira-implement:1.0.0:01",
                "tpl:jira-implement:1.0.0:02",
              ],
            },
          ],
          steps: [
            {
              id: "tpl:jira-implement:1.0.0:01",
              title: "Load Jira preset brief",
              type: "tool",
              repositoryOperation: "read",
              instructions: "Load MM-901.",
              tool: { id: "jira.load_preset_brief", inputs: { issueKey: "MM-901" } },
            },
            {
              id: "tpl:jira-implement:1.0.0:02",
              title: "Assess existing implementation state",
              type: "skill",
              repositoryOperation: "write",
              instructions: "Assess MM-901.",
              annotations: {
                issueImplementRole: "moonspec-remediation-loop",
                remediationLoop: { hardMaxAttempts: 6 },
              },
              skill: { id: "auto", args: {} },
            },
          ],
        },
      },
    });

    expect(draft.taskInstructions).toBe(
      "Run Jira Implement for MM-901.\n\nLoad MM-901.\n\nAssess MM-901.",
    );
    expect(draft.steps.map((step) => step.title)).toEqual([
      "Load Jira preset brief",
      "Assess existing implementation state",
    ]);
    expect(draft.steps.map((step) => step.repositoryOperation)).toEqual([
      "read",
      "write",
    ]);
    expect(draft.steps[1]?.annotations).toEqual({
      issueImplementRole: "moonspec-remediation-loop",
      remediationLoop: { hardMaxAttempts: 6 },
    });
    expect(draft.appliedTemplates).toEqual([
      {
        slug: "jira-implement",
        inputs: {},
        stepIds: [
          "tpl:jira-implement:1.0.0:01",
          "tpl:jira-implement:1.0.0:02",
        ],
        appliedAt: "",
        capabilities: [],
      },
    ]);
  });

  it("carries step source provenance from workflow drafts (MoonLadderStudios/MoonMind#5623)", () => {
    const source = {
      kind: "preset-derived",
      presetId: "mm-578-preset",
      presetDigest: "digest-1",
      includePath: ["root", "fetch"],
      originalStepId: "fetch-jira-issue",
    };
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:tool-source",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Fetch and implement MM-578.",
          steps: [
            {
              id: "tpl:mm-578-preset:1:01",
              type: "tool",
              instructions: "Fetch MM-578.",
              tool: { type: "tool", id: "jira.get_issue", inputs: { issueKey: "MM-578" } },
              source,
            },
            {
              id: "tpl:jira-implement:1:02",
              type: "skill",
              instructions: "Implement MM-578.",
              skill: { id: "moonspec-orchestrate", args: { issueKey: "MM-578" } },
              presetProvenance: {
                root: { slug: "jira-implement" },
                source: {
                  slug: "jira-implement",
                  presetDigest: "digest-2",
                  stepIndex: 2,
                  originalStepId: "implement",
                },
                path: ["jira-implement"],
              },
            },
            { id: "manual", instructions: "Summarize." },
          ],
        },
      },
    });

    expect(draft.steps.map((step) => step.source)).toEqual([
      source,
      {
        kind: "preset-derived",
        presetSlug: "jira-implement",
        presetDigest: "digest-2",
        includePath: ["jira-implement"],
        originalStepId: "implement",
      },
      undefined,
    ]);
    expect(draft.steps[0]?.tool).toEqual({
      type: "tool",
      id: "jira.get_issue",
      inputs: { issueKey: "MM-578" },
    });
  });

  it("preserves Skill inputs and saved input contract digest from workflow drafts", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:skill-digest",
      workflowType: "MoonMind.UserWorkflow",
      targetRuntime: "codex_cli",
      inputParameters: {
        workflow: {
          instructions: "Run schema skill.",
          steps: [
            {
              id: "schema-step",
              type: "skill",
              skill: {
                id: "schema.skill",
                inputs: { repository: "MoonLadderStudios/MoonMind" },
                inputContractDigest: "sha256:pinned-contract",
              },
            },
          ],
        },
      },
    });

    expect(draft.steps[0]?.skillArgs).toEqual({
      repository: "MoonLadderStudios/MoonMind",
    });
    expect(draft.steps[0]?.skillInputContractDigest).toBe(
      "sha256:pinned-contract",
    );
  });

  it("prefers authoritative draft.workflow when it carries the full preset expansion", () => {
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:canonical-workflow-snapshot",
        workflowType: "MoonMind.UserWorkflow",
        taskInputSnapshot: {
          available: true,
          artifactRef: "art-snapshot",
          snapshotVersion: 1,
          sourceKind: "create",
          reconstructionMode: "authoritative",
          disabledReasons: {},
          fallbackEvidenceRefs: [],
        },
        inputParameters: {
          workflow: {
            instructions: "Run Jira Implement for MM-902.",
            steps: [
              {
                id: "tpl:jira-implement:1.0.0:01",
                title: "Load Jira preset brief",
                instructions: "Load MM-902.",
              },
            ],
          },
        },
      },
      {
        snapshotVersion: 1,
        source: { kind: "create" },
        draft: {
          workflowShape: "multi_step",
          workflow: {
            instructions: "Run Jira Implement for MM-902.",
            appliedStepTemplates: [
              {
                slug: "jira-implement",
                stepIds: [
                  "tpl:jira-implement:1.0.0:01",
                  "tpl:jira-implement:1.0.0:02",
                  "tpl:jira-implement:1.0.0:03",
                ],
              },
            ],
            steps: [
              {
                id: "tpl:jira-implement:1.0.0:01",
                title: "Load Jira preset brief",
                instructions: "Load MM-902.",
              },
              {
                id: "tpl:jira-implement:1.0.0:02",
                title: "Assess existing implementation state",
                instructions: "Assess MM-902.",
              },
              {
                id: "tpl:jira-implement:1.0.0:03",
                title: "Finalize Jira status",
                instructions: "Finalize MM-902.",
                skill: { id: "jira-issue-updater", args: {} },
              },
            ],
          },
        },
      },
    );

    expect(draft.steps.map((step) => step.title)).toEqual([
      "Load Jira preset brief",
      "Assess existing implementation state",
      "Finalize Jira status",
    ]);
    expect(draft.appliedTemplates[0]?.slug).toBe("jira-implement");
  });

  it("preserves Skill input contract digests from saved drafts", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:skill-contract-digest",
      workflowType: "MoonMind.UserWorkflow",
      inputParameters: {
        workflow: {
          instructions: "Edit a saved Skill draft.",
          steps: [
            {
              type: "skill",
              instructions: "Use the saved structured values.",
              skill: {
                id: "schema.skill",
                inputContractDigest: "sha256:saved-contract",
                args: { repository: "MoonLadderStudios/MoonMind" },
              },
            },
          ],
        },
      },
    });

    expect(draft.steps[0]?.skillInputContractDigest).toBe(
      "sha256:saved-contract",
    );
    expect(draft.steps[0]?.skillArgs).toEqual({
      repository: "MoonLadderStudios/MoonMind",
    });
  });
});


describe('MoonLadderStudios/MoonMind#4636 nullable authored reconstruction', () => {
  it.each(['workflow', 'task'])('retains %s raw omission/null/mixed intent', (container) => {
    for (const selection of [{}, { modelTier: 2 }, { model: null, effort: null }, { modelTier: 2, effort: 'max', tierFallback: 'strict' }]) {
      const draft = buildTemporalSubmissionDraftFromExecution({ workflowId: 'issue-4636', workflowType: 'MoonMind.UserWorkflow', inputParameters: { model: 'old-model', effort: 'old-effort', [container]: { instructions: 'Work', runtime: selection } } });
      expect(draft.modelSelection).toEqual(selection);
    }
  });
});

describe("MoonLadderStudios/MoonMind#2619 source intent round-trip", () => {
  it("hydrates an object-form repository target with its branch and connection", () => {
    const repository = {
      provider: "git",
      connectionRef: "repository-connection:team-gitlab",
      repository: { name: "gitlab.example.com/platform/deployer" },
      branch: { name: "develop" },
    };
    const draft = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:object-repository",
        workflowType: "MoonMind.UserWorkflow",
        inputParameters: {
          repository,
          workflow: { instructions: "Deploy.", publish: { mode: "branch" } },
        },
      },
      { draft: { repository, workflow: { instructions: "Deploy." } } },
    );

    expect(draft.repository).toBe("gitlab.example.com/platform/deployer");
    expect(draft.branch).toBe("develop");
    expect(draft.repositoryTarget).toEqual(repository);
  });

  it("keeps a bare repository name branchless with no invented target", () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:bare-repository",
      workflowType: "MoonMind.UserWorkflow",
      inputParameters: {
        repository: "MoonLadderStudios/MoonMind",
        workflow: { instructions: "Summarize." },
      },
    });

    expect(draft.repository).toBe("MoonLadderStudios/MoonMind");
    expect(draft.branch).toBeNull();
    expect(draft.repositoryTarget).toBeNull();
    expect(draft.workspace).toBeNull();
  });

  it("hydrates the admitted workspace source from the snapshot or run parameters", () => {
    const workspace = {
      workspaceSource: {
        kind: "repository",
        repository: "octo/public",
        accessMode: "anonymous",
      },
    };
    const fromSnapshot = buildTemporalSubmissionDraftFromExecution(
      {
        workflowId: "mm:anonymous-snapshot",
        workflowType: "MoonMind.UserWorkflow",
        inputParameters: { repository: "octo/public" },
      },
      {
        draft: {
          repository: "octo/public",
          workspace,
          workflow: { instructions: "Read it." },
        },
      },
    );
    const fromParameters = buildTemporalSubmissionDraftFromExecution({
      workflowId: "mm:anonymous-parameters",
      workflowType: "MoonMind.UserWorkflow",
      inputParameters: {
        repository: "octo/public",
        workspaceSpec: workspace,
        workflow: { instructions: "Read it." },
      },
    });

    expect(fromSnapshot.workspace).toEqual(workspace);
    expect(fromParameters.workspace).toEqual(workspace);
  });
});

describe('assessment project historical context', () => {
  const snapshot = {
    schemaVersion: 'assessment-project/v1', projectId: 'payments', projectName: 'Payments',
    environmentId: 'production', environmentName: 'Production', sourceVersion: 3,
    purpose: 'Assess controls', boundaries: 'Payments service only',
    configuration: { id: 'production', name: 'Production', assets: ['payments-api'] },
    digest: 'a'.repeat(64),
  };
  it.each(['edit-for-rerun', 'rerun'])('restores the recorded snapshot for %s, without resolving current Settings', () => {
    const draft = buildTemporalSubmissionDraftFromExecution({
      workflowId: 'assessment-history', inputParameters: { assessmentProject: snapshot, workflow: { instructions: 'Assess retained evidence' } },
    });
    expect(draft.assessmentProject).toEqual(snapshot);
    expect(draft.assessmentProject).not.toBe(snapshot);
  });
  it('prefers an authoritative artifact draft and respects explicit context removal', () => {
    const execution = { workflowId: 'assessment-history', inputParameters: { assessmentProject: snapshot, workflow: { instructions: 'Assess retained evidence' } } };
    const archived = { ...snapshot, sourceVersion: 1 };
    expect(buildTemporalSubmissionDraftFromExecution(execution, { draft: { assessmentProject: archived } }).assessmentProject).toEqual(archived);
    expect(buildTemporalSubmissionDraftFromExecution(execution, { draft: { assessmentProject: null } }).assessmentProject).toBeNull();
    expect(buildTemporalSubmissionDraftFromExecution({ ...execution, inputParameters: { ...execution.inputParameters, assessmentProject: null } }, { assessmentProject: snapshot }).assessmentProject).toBeNull();
  });
});

describe('assessment authorization historical reconstruction', () => {
  const review = { schemaVersion: 'assessment-engagement/v1', authorizationRef: 'payments', authorizationGeneration: 'generation-2', scopeDigest: 'scope-digest', proposalDigest: 'proposal-digest', scope: { maxJobs: 2 }, sections: [{ label: 'Validity', items: ['Original fixed window'] }], limitations: [] };
  it('copies recorded authority without reading current settings or refreshing its window', () => {
    const draft = buildTemporalSubmissionDraftFromExecution({ workflowId: 'historic', inputParameters: { assessmentAuthorizationRef: 'payments', assessmentReview: review, assessmentScope: review.scope, workflow: { instructions: 'Inspect retained evidence' } } });
    expect(draft.assessmentAuthorizationRef).toBe('payments');
    expect(draft.assessmentReview).toEqual(review);
    expect(draft.assessmentReview).not.toBe(review);
    expect(draft.assessmentScope).toEqual(review.scope);
    expect(draft.assessmentScope).not.toBe(review.scope);
  });
  it('does not resurrect explicitly cleared authority from an old input artifact', () => {
    const draft = buildTemporalSubmissionDraftFromExecution({ workflowId: 'historic', inputParameters: { assessmentAuthorizationRef: null, assessmentReview: null, assessmentScope: null, workflow: { instructions: 'Keep this task' } } }, { assessmentAuthorizationRef: 'payments', assessmentReview: review, assessmentScope: review.scope });
    expect(draft.assessmentAuthorizationRef).toBe('');
    expect(draft.assessmentReview).toBeNull();
    expect(draft.assessmentScope).toBeNull();
  });
});

describe("resolveTaskSubmitPageMode", () => {
  it("edits a workflow only as a new run of a finished workflow", () => {
    expect(resolveTaskSubmitPageMode("?rerunExecutionId=mm%3Adone&mode=edit")).toEqual({
      mode: "rerun",
      intent: "edit-for-rerun",
      executionId: "mm:done",
    });
  });

  it("opens a retired in-place edit link as that workflow's edit for rerun", () => {
    // A bookmarked ?editExecutionId= link keeps its source workflow, so it can
    // never submit unrelated new work; a running workflow refuses the draft.
    expect(resolveTaskSubmitPageMode("?editExecutionId=mm%3Arunning")).toEqual({
      mode: "rerun",
      intent: "edit-for-rerun",
      executionId: "mm:running",
    });
  });
});
