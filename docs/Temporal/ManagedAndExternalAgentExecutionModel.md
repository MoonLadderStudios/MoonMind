# Managed and External Agent Execution Model

**Document Class:** Canonical declarative  
**Owners:** MoonMind Platform  
**Authority:** Unified Temporal lifecycle and ownership model for true agent execution: the Omnigent agent backend, the direct managed compatibility runtimes, and external delegation

## Related documents

- [`docs/Temporal/WorkflowExecutionProductModel.md`](./WorkflowExecutionProductModel.md)
- [`docs/Temporal/ActivityCatalogAndWorkerTopology.md`](./ActivityCatalogAndWorkerTopology.md)
- [`docs/Temporal/WorkflowArtifactSystemDesign.md`](./WorkflowArtifactSystemDesign.md)
- [`docs/Temporal/ErrorTaxonomy.md`](./ErrorTaxonomy.md)
- [`docs/Security/ProviderProfiles.md`](../Security/ProviderProfiles.md)
- [`docs/Steps/SkillSystem.md`](../Steps/SkillSystem.md)
- [`docs/Workflows/WorkspaceLocators.md`](../Workflows/WorkspaceLocators.md)
- [`docs/Workflows/CheckpointBranchSystem.md`](../Workflows/CheckpointBranchSystem.md)
- [`docs/Workflows/GitHubIssueStatusStateMachineDesign.md`](../Workflows/GitHubIssueStatusStateMachineDesign.md)
- [`docs/UI/HarnessProfileBackendSelection.md`](../UI/HarnessProfileBackendSelection.md)
- [`docs/Omnigent/CodexCreateToHostContract.md`](../Omnigent/CodexCreateToHostContract.md) (the normal Create-to-host journey for Codex)
- [`docs/Omnigent/OmnigentAdapter.md`](../Omnigent/OmnigentAdapter.md)
- [`docs/Omnigent/OmnigentHostOAuth.md`](../Omnigent/OmnigentHostOAuth.md)
- [`docs/ManagedAgents/CodexCliManagedSessions.md`](../ManagedAgents/CodexCliManagedSessions.md)

---

## 1. Objective and boundary

MoonMind treats a true agent runtime as a durable execution lifecycle rather than a long-blocking model call. This document defines the `MoonMind.AgentRun` boundary, its canonical contracts and ownership, the three execution lanes, and their capacity, workspace, evidence, recovery, and cleanup rules. It does not cover Skill storage or precedence, generic Container Jobs, ordinary `mm.activity.llm` calls, or provider API schemas; a Docker-backed tool stays on the generic workload path unless it launches a true agent runtime.

---

## 2. Product and Temporal hierarchy

`MoonMind.UserWorkflow` is the root Workflow Execution. It owns product orchestration, Step ordering, compact Step status, cancellation propagation, and post-run handling. A Step that requires a true agent runtime starts one `MoonMind.AgentRun` child workflow.

```text
Workflow Execution: MoonMind.UserWorkflow
  -> ordinary Step activity
  -> MoonMind.AgentRun child workflow
       -> Omnigent, direct managed runtime, or external provider
  -> validation / publishing Step
```

`MoonMind.AgentRun` owns exactly one agent execution lifecycle; adapters translate canonical contracts to provider operations; activities own side effects; Provider Profile Manager owns account capacity and cooldown; runtime and bridge stores own retry-safe process and session identity; and the artifact system owns large inputs, outputs, logs, and evidence. A runtime process, container, session, or host id is never the product workflow identity.

### Durable attempt completion

An admitted execution keeps its immutable request, admission epoch, profile capacity, and session identity across Activity redelivery ([Canonical Turn Command Boundary](../Omnigent/CanonicalTurnCommandBoundary.md#continuation-versus-cleanup)). A timeout is not proof that the remote operation stopped, so a revoked delivery leaves the session and its resources for the replacement owner. Janitors take over an active binding only after the authoritative Temporal execution is closed; missing ownership evidence preserves resources and reports the gap.

The runtime binding records immutable turn, compute, verification, saved-work, and publication receipts. The resolved Skill owns remediation choices and terminal verdicts; the host supplies bounded same-session delivery and cumulative budgets, and evidence read retries launch no provider turn. A Skill's continuation stays intermediate until its declared terminal evidence validates, but a same-session continuation reporting the same progress key makes the Skill's recorded manual-review or failed disposition terminal, so the parent does not repeat an attempt that cannot progress. Evidence naming no execution is malformed and repaired by rerunning the Skill's result helper; only evidence bound to another execution is stale.

Save, restore, and publication share a database-owned finalization lock and re-read committed receipts after acquiring it, and the publisher verifies the exact remote candidate head even after a lost acknowledgement. Verified primary completion survives auxiliary cleanup and issue-synchronization failures, whose pending evidence stays explicit. Unpublished Git ancestry travels in a scanned, bounded bundle, because a branch name or deleted workspace is insufficient. Cold finalization restores the original sandbox owner from verified artifacts without reacquiring a provider host, validating inputs, plan, digests, head, and content first, and never overwrites an existing changed workspace.

---

## 3. Canonical contract rule

All agent-facing activities and adapters return canonical contracts directly; workflow code never consumes provider-shaped alternatives or rebuilds canonical objects from partial dictionaries. `moonmind/schemas/agent_runtime_models.py` owns the schemas.

- **`AgentExecutionRequest`** names the agent (`agentKind`, `agentId`) and `executionProfileRef` and carries correlation and idempotency identity, instruction and input artifact refs, workspace context, the immutable `resolvedSkillsetRef`, and approval, retry, timeout, and callback policies. Large content travels as artifact refs; credentials, provider tokens, daemon-visible paths, and mutable provider state never belong in it.
- **`AgentRunHandle`** is the stable identity for later status, result, cancellation, or callback correlation; provider ids stay in canonical metadata.
- **`AgentRunStatus`** is one of `queued`, `awaiting_slot`, `launching`, `running`, `awaiting_callback`, `awaiting_feedback`, `awaiting_approval`, `intervention_requested`, `collecting_results`, `completed`, `failed`, `canceled`, or `timed_out`. `awaiting_slot` means a required resource (profile capacity, host count, or a container-job slot) is not yet acquired, and metadata names the exact reason and authority. [Docker Backend Service](../ManagedAgents/DockerBackendService.md#111-fixed-limits) owns container-job resource limits.
- **`AgentRunResult`** is compact (output refs, summary, metrics, diagnostics ref, `failureClass`, `providerErrorCode`, `retryRecommendation`, metadata); large streams and reports stay in artifacts. Rate-limit evidence keeps a stable classification, bounded attempt summaries, retry usefulness, and cooldown effects.

Every start-like side effect uses `idempotencyKey` or a deterministic execution tuple, so repeated activities for one logical request reuse durable provider, process, session, and host identity instead of creating duplicate work.

### 3.1 Input materialization

Planning links each declared artifact to the actual workflow/run through the artifact owner before dispatch, and the host checks ownership and materializes bytes before launch. A caller-supplied path is never proof of materialization; missing, foreign, or unreadable evidence prevents launch. Declared recovery evidence (`gateResultRef`, `remainingWorkRef`) follows the same rule, and the host supplies `gateResultPath` and `remainingWorkPath` without interpreting verifier findings ([Remediation Verification Cadence](../Workflows/RemediationVerificationCadence.md)).

A ready workspace proves repository readiness, not delivery of the next step's evidence. Re-admission verifies ownership, integrity, size, and containment while preserving candidate edits, and stages replacement inputs before atomically swapping them in. The ready-host lease persists the verified path mapping, so an Activity restart before first-turn delivery recovers the same inputs without another host or a changed candidate.

---

## 4. Execution lanes

Three ownership patterns sit behind the same canonical contracts. Omnigent is the normal agent backend; the direct managed runtimes are compatibility Backends selectable under Advanced ([selection design](../UI/HarnessProfileBackendSelection.md)).

| Lane | Canonical identity | Who owns the live runtime | Who owns materialization and durable evidence |
| --- | --- | --- | --- |
| Omnigent | `agentKind=external`, `agentId=omnigent` | Stock Omnigent host/runner | The plan's recorded realizer, MoonMind host coordinator, bridge, artifacts |
| Direct managed runtime/session | `agentKind=managed` (`codex_cli`, `claude_code`) | MoonMind-supervised CLI/runtime | Managed adapter, supervisor, session store, artifacts |
| External delegation | `agentKind=external` (for example `openclaw`) | External provider | Provider adapter plus MoonMind artifacts/mappings |

---

## 5. External delegation lane

An external adapter delegates to a system MoonMind does not run. It translates the request to provider transport, exchanges artifacts by reference, delivers the immutable resolved Skill snapshot, normalizes provider status and results into canonical contracts, and keeps provider details in metadata. `external_adapter_registry.py` registers an adapter only when its provider is enabled; OpenClaw and Omnigent are streaming gateways run through one bounded `integration.<id>.execute` Activity, except that Omnigent plans dispatch to their recorded realizer (§7.1).

---

## 6. Direct managed lane

A direct managed adapter launches and supervises the runtime itself: direct Codex (`codex_cli`) as a workflow-scoped managed session and direct Claude Code (`claude_code`) as one-shot runs. It resolves the runtime and Provider Profile, acquires capacity, resolves the workspace, materializes the Skill snapshot, supervises the process, records logs and lifecycle durably, handles intervention, cancellation, timeout, and cleanup, and releases capacity only after the credential consumer stops. Managed runtimes run long, keep auth state, and stream logs, so they are launched asynchronously and supervised durably rather than modeled as one long Activity.

Each managed-session turn reconciles `.moonmind/attachments/` to its declared `inputRefs` (including an empty set), removing stale briefs and reports only after replacements are admitted and never resetting the candidate repository.

Runtime capability admission is closed over the launch mode. A one-shot process may use only operations that finish before it exits, so a tool whose contract needs a later callback is rejected or hidden when no durable same-session continuation owner exists. For the same reason the direct Claude Code launcher sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` after profile materialization (profiles cannot relax it) and denies deferred wakeup tools, and the Omnigent host sets the same variable for every `claude-native` host class: the step settles when the turn ends and the host is removed, so background work would finish with no owner to resume the session or write its outputs.

---

## 7. Omnigent lane

### 7.1 Identity and topology

The canonical request is `agentKind=external`, `agentId=omnigent`, with `executionProfileRef` naming the selected Provider Profile.

New Omnigent work has one lifecycle owner: the persisted execution plan's recorded realizer. Workflow Create, `moonmind workflow run`, and Omnigent child plans submit through the task envelope, which persists the immutable plan before scheduling; a raw request that names or defaults to Omnigent is rejected with `omnigent_product_boundary_required` ([Executions API](../Api/ExecutionsApiContract.md)). `generic-omnigent-host@1` runs through `integration.omnigent.profile_bound_execute`, a replay-visible name. The workflow acquires the Provider Profile lease before the Activity; the realizer then owns host binding and lease, on-demand host launch, exact host registration and harness readiness, the bridge-authorized session and first turn, event and snapshot observation, harvest, and host cleanup, and the profile is released last ([Omnigent Adapter](../Omnigent/OmnigentAdapter.md#6-durable-lifecycle)). AgentRun starts no second supervisor around it.

Recurring schedules compile the same plan and recompile frozen inputs per occurrence ([Temporal Scheduling](./TemporalScheduling.md)). A profiled AgentRun with no persisted plan, and a plan recording the retired `codex-profile-bound@1` realizer, fail closed with `OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE`. An admitted child never re-evaluates admission, so blocking new admission cannot disable replay, query, cancellation, cleanup, or historical reads.

### 7.2 Why the identity stays external

Omnigent remains the live session provider while MoonMind manages its host and credentials, so it has no second `managed` alias. The top-level identity describes the session provider, not who issued `docker run`. Keeping `external/omnigent` preserves one bridge, checkpoint, policy, metric, and UI identity, keeps the stock Omnigent protocol visible at the adapter boundary, lets host materialization evolve without changing workflow identity, and distinguishes this lane from direct Codex sessions.

### 7.3 Retained session supervisor

`MoonMind.OmnigentSession` remains only for sessions admitted before plan admission ([lifecycle](./WorkflowTypeCatalogAndLifecycle.md#114-moonmindomnigentsession-lifecycle)). Its input and queries carry only immutable identities and refs, never intent bodies, provider payloads, credentials, or host paths. Its host-launch Activity fails with non-retryable `OmnigentExecutionRealizerUnavailable`, so it cannot start a host, but its failure handling still stops the session and recorded host in retryable phases. A deadline first takes a fresh bounded event read and snapshot, so timeout cannot overwrite proven completion. If cleanup exhausts, the primary result stays authoritative, the session becomes `cleanup_incomplete` with a fence-claimable janitor handoff, and capacity is not released early.

### 7.4 Launch modes and image authority

The versioned launch policy's only admitted host mode is deterministic on-demand Docker: one lease-owned, run-dedicated stock host, no idle host, no manual `hostId` editing. Stored static Compose plans stay readable but fail closed ([Omnigent Adapter](../Omnigent/OmnigentAdapter.md#5-launch-modes)). `OMNIGENT_CODEX_HOST_LAUNCH_PROFILE` only configures the host substrate; it neither opts in nor chooses the policy.

A mutable tag such as `latest` is reconciliation input, never launch authority. MoonMind resolves stock images to repository digests through its trusted image boundary and binds the installed same-repository host and server digests at fresh admission; an explicitly requested Host Class stays exact, a foreign host family fails closed, and an unresolvable tag without a safe local digest fails activation with readiness evidence ([Policy Authority](../Omnigent/PolicyAuthority.md#bootstrap-migration), [Shared Host Image](../Omnigent/SharedHostImage.md)). Server authority is the running Compose container's observed digest, not a newly pulled tag or the diagnostic `Config.Image`, and live launch attestation requires the selected policy reference among those digests. An admitted plan replaces an idle OAuth binding's cached launch; a binding with an active host lease keeps its launch until the lease drains.

Image resolution, provider validation, and deployment qualification run in a lifespan-owned background reconciler with bounded backoff, so API startup waits for neither it nor active credential leases; health reports API/database availability while admission still requires validated runtime evidence. `MOONMIND_OMNIGENT_BOOTSTRAP_STATE_PATH` and `MOONMIND_OMNIGENT_RESOLVED_IMAGES_PATH` name one deployment's sole evidence destination, and test containers mask that state so their probes cannot consume or replace live evidence.

### 7.5 Unattended launch defaults

Nobody answers prompts in a step's terminal, and launching the workflow is the operator's authorization, so every workflow-step harness pins a no-prompt permission mode instead of inheriting a CLI or account default that an upgrade can change. `claude-native` launches with `--permission-mode bypassPermissions`, matching the direct launcher's `--dangerously-skip-permissions`; Claude Code's account default (`auto`) would otherwise let its classifier refuse requested work such as queueing pr-resolver children. `codex-native` launches with `--sandbox danger-full-access --ask-for-approval never` (Omnigent's Full Access preset): the host container is the isolation boundary, and Codex's bubblewrap sandbox cannot create namespaces there, so a sandboxed command always asks to run unsandboxed.

An authored `terminalLaunchArgs` choice is kept only if it never asks: Claude `bypassPermissions`, `dontAsk` or `--dangerously-skip-permissions`; Codex approval `never` or the bypass flag, with an authored sandbox kept and a missing half defaulted. Anything else, `--restricted` and `--full-auto` included, fails before a session or fork exists, with `omnigent_launch_permission_prompts` (`do_not_retry`) naming it; a retry still reattaches what its attempt already has. Interactive sessions keep any choice. Profile and settings files are not read. OpenCode has no permission mode: Omnigent policy, which also enforces deployment deny rules, decides each tool call (allow runs, deny rejects, ask waits for a person), and MoonMind configures none.

A prompt that still appears holds the session `running` ([Omnigent Bridge](../Omnigent/OmnigentBridge.md) §9.3). An operator can answer it within the step's progress-stall window; after that the attempt fails with `OMNIGENT_APPROVAL_UNANSWERED` (`do_not_retry`: a retry would reach the same prompt), and the summary names it, or the policy and tool behind an ask.

Claude sessions also deny `ScheduleWakeup`, merged into any authored `--disallowedTools` whatever the permission mode, because a step ends with its turn and no owner remains to resume a deferred wakeup.

A session authored with `toolAccess: none` runs no tool: Claude launches with `dontAsk` and denies every tool and the `omnigent` MCP server, and other harnesses fail with `omnigent_tool_access_unsupported` before a session exists ([schedule conversion](./WorkflowSchedulingGuide.md#natural-language-conversion)).

The bridge row freezes launch defaults when the attempt is first persisted, before session creation; every driver and retry uses that decision, and rows frozen before a harness default or the deny keep their recorded arguments. For a retained row with no saved default, MoonMind first searches the provider's bounded session inventory by the original MoonMind identity and reattaches a match; conflicts, duplicates, or an incomplete lookup create nothing, and only a confirmed no-match freezes current defaults and creates a session.

A response ending in matched tool output while the session remains active is not terminal evidence. The driver requests same-session continuation only when its caller owns that recovery; other hosts keep polling within the turn deadline.

---

## 8. Provider Profile capacity and cooldown

Provider Profile Manager is authoritative for provider account capacity ([Provider Profiles](../Security/ProviderProfiles.md#9-provider-profile-manager)). Adapters, hosts, Docker workers, and sessions may apply narrower limits but cannot create capacity. For a mutable OAuth profile, direct runtime, Omnigent host, and OAuth enrollment, repair, validation, reconnect, and disconnect consumers together stay within `max_parallel_runs`, which the first-party Codex and Claude OAuth contract fixes at 1.

Selection never silently changes the chosen profile; a retry keeps it unless an explicit reroute policy authorizes another before credential use. Lease ownership is deterministic and purpose-aware, and a host lease or container-job slot never replaces it. Capacity is released only after every credential consumer is stopped or safely reconciled.

### 8a. Shared capacity scopes: one accounting, one throttle owner

Profiles drawing from one upstream allowance share a capacity scope (`provider_capacity_scopes`). A grant needs room under both the profile ceiling and the scope's effective limit, using the same purpose/cost accounting: admitted execution and provider-consuming validation spend the scope, local credential repair does not, and unreconciled grants stay spent until the durable ledger resolves them.

- Consumption stays attributed to the scope admitted with the lease. A Profile edit that moves scopes stays pending until affected use drains, with new admissions on the old scope blocked meanwhile. New limits constrain only new grants, and a stale refresh cannot roll back a newer limit or re-enable a disabled scope.
- The scope is the single throttle owner (`additive-increase-multiplicative-decrease@1`). A validated 429 report, checked against attempt, Profile, scope, and generation, halves the effective limit once per cooldown episode and arms the deadline; duplicate reports cannot halve again or extend it. Credential failure, host exhaustion, and upstream quota stay distinct causes.
- Cooldown expiry reopens attempts up to the reduced limit, and recovery adds at most one slot per 300 seconds up to the configured ceiling and never revives a disabled scope. Missing or corrupt records are a reconciliation problem, never capacity inferred from profile maxima.

---

## 9. Host, session, and policy capacity

Execution may be blocked independently by profile capacity, OAuth hosts per profile, sessions per host, aggregate generic-host count and cold-launch rate, container-job slots, resource, network, or approval policy, and workspace availability. Status names the blocking layer, and success at one layer never bypasses another. Generic-host preadmission checks the host ceiling and cold-launch rate against the durable lease ledger; workflow timers own the wait without occupying an execution Activity or consuming a host attempt, and atomic allocation remains the final fence. For OAuth Codex Omnigent execution the safe topology is one profile lease, one host lease, one host, and one session.

---

## 10. Workspace authority

Durable payloads carry the canonical `WorkspaceLocator` ([Workspace Locators](../Workflows/WorkspaceLocators.md)), never raw host paths. Only the owning worker resolves a locator, validating runtime and run identity, containment, and symlinks, and translating to the Docker daemon's namespace when required. An external-state locator is artifact authority, not a path; a managed locator must match the current runtime and AgentRun store; legacy `workspacePath` fields and arbitrary absolute paths create no authority. Host-side Git trusts only the exact resolved workspace per command, so a repository shared between worker and runtime UIDs works without a global trust exemption. Cleanup removes only state owned by the matching run or lease.

[Workflow Publishing](../Workflows/WorkflowPublishing.md) owns publication evidence. Here, PR discovery for a publication that added no commits requires the workflow's own previously accepted head matched against the current PR head, because an unchanged shared base grants no authority. The workspace owner fetches the authored base with the same repository credential before publication, so a candidate-only clone stays publishable, and an unavailable base stops publication rather than substituting another branch.

---

## 11. Runtime filesystem and network policy

### 11.1 Direct managed runtimes

Direct managed runtimes receive a workflow-scoped workspace and artifact area, profile-materialized credentials, an immutable Skill projection, and bounded temporary state; runtime-owned environment values override untrusted passthrough. Worker-side reads of runtime-writable state reject symlink ancestors and non-regular files, and writes replace a fresh inode in a pinned parent, so a runtime cannot redirect worker I/O. Container-task environment values become Docker container settings only, never the worker's own process environment, search path, loader, or daemon selection. Launches inherit only standard execution context (paths, locale, temporary directories, proxy, TLS) and `MOONMIND_URL`; worker database, signing, cloud, and unrelated values are not forwarded. Root-launched Claude processes drop to the runtime UID/GID before profile environment can affect the executable or loader.

A runtime requiring `execution.fanout` (from a resolved Skill's `sideEffect.kind: enqueue_children`) receives a separate short-lived fan-out bearer after policy authorization ([Required Capabilities §7.5](../Workflows/RequiredCapabilities.md#75-executionfanout)). Authorization comes from immutable resolved-Skill provenance, so repo/local Skills are denied before launch, and Omnigent hosts expose the bearer only through a lease-owned read-only file. `MOONMIND_REPOSITORY_CONNECTION_REF` comes only from the canonical workspace request, never ambient or profile environment. Merge automation resolver children require `git`, `gh`, and `docker` capabilities, including historical templates; `docker` means the API-owned Docker Backend, not a daemon socket.

### 11.2 OAuth Omnigent hosts

[Omnigent Adapter](../Omnigent/OmnigentAdapter.md#82-host-filesystem-classes) owns the host filesystem classes, which keep credentials, Omnigent state, workspace, read-only Skills and tools, and temporary storage separate. A Docker network name is not proof of restricted egress: that claim requires an enforced network, proxy, or firewall boundary, and an unrealizable policy fails closed rather than selecting a broader network or different host mode.

---

## 12. Resolved Skill delivery

Skill resolution happens before `MoonMind.AgentRun`; the child and adapters consume an immutable `resolvedSkillsetRef` and never re-resolve sources on retry. Managed runtimes materialize it into the workspace, Omnigent hosts receive a read-only projection, and remote systems receive bundles or provider-accessible artifacts. Adapters provide transport only and do not duplicate Skill logic. A required CLI, authentication, repository access, or mutation authority is preflighted in both the host and the runner environment before the run claims it.

---

## 13. Artifact and evidence authority

The artifact system is authoritative for large and durable evidence; runtime-local files, provider resources, and live streams are observations until captured through an artifact contract. Lanes publish bounded journals, snapshots, output manifests, diff evidence, redacted diagnostics, safe ids and refs, and cleanup and lease-release evidence. A failed live subscriber transport never blocks terminal completion or durable capture.

Publication preserves a verifier's typed acceptance contract: compact metadata keeps the exact subject, scope, mandatory requirements, completion target, and freshness, and projection or compaction never invents a verdict, fills requirements, or drops expiry. An accepted assessment artifact stays the controlling input for downstream issue steps; their local assessment paths do not authorize replacing it.

Terminal-contract validation precedes releasing the workspace, retry budget, credential lease, or cleanup authority. A successful exit with missing evidence is a recoverable failure (§16.1), and exhaustion routes to checkpoint preservation when repository mutation was authorized.

---

## 14. Observability and UI projection

`MoonMind.AgentRun` emits durable lifecycle state so Workflow Detail can show, without a provider-specific dashboard, what was selected, why execution waits, what was created and produced, and whether cleanup and capacity release finished. For Omnigent the bridge attempt envelope exists before side effects, so a failed launch with zero provider events still shows failure class, stable code, safe ids, diagnostics, cleanup, profile release, and recommended action. Direct Codex sessions emit equivalent bridge-facing evidence, and process-local live buffers are never the durability boundary.

---

## 15. Cancellation and intervention

Cancellation propagates from `MoonMind.UserWorkflow` to the active `MoonMind.AgentRun`, which makes a bounded best-effort call to the lane's control surface and records the outcome; Omnigent controls are authorized against the durable bridge and host lease. Intervention and approval stay separate from log viewing, and changing instructions, runtime, profile, or publish mode uses an explicit continuation or branch rather than mutating input. Cleanup continues after cancellation, and a detached process is not MoonMind-managed work unless durable supervision continues.

GitHub issue attempts carry a version-2 comment lease that AgentRun confirms before launch and renews ([GitHub Issue Status State Machine](../Workflows/GitHubIssueStatusStateMachineDesign.md)). A run still queued for capacity has not started work, so its reservation lapses. Losing the last confirmed lease cancels execution through the preservation and cleanup owner, and expiry grants no deletion or completion authority.

---

## 15.1 Execution budget

The workflow admits one `executionBudget` from `timeoutPolicy` per logical step, and its clock, consumption, progress, and attempt identities travel through AgentRun, OmnigentSession, Activities, and successors. Activity timeouts derive centrally, and older histories keep named replay paths.

| Field | Meaning |
|---|---|
| `timeout_seconds` | Base window. A run that cannot demonstrate progress ends here. |
| `max_timeout_seconds` | Hard ceiling. No observed progress extends a run past this. |
| `progress_stall_seconds` | How long observed progress may go stale before an over-base run is treated as stuck. |
| `execution_budget_mode` | `progress_aware` or `flat`. |

Omitted fields use kind-specific defaults, the stall window cannot exceed the base, and both obey the absolute cap. Initial capacity queueing and explicit safe-boundary pauses are excluded; cooldown and automatic retries consume the original allowance, and only an explicit full retry admits a new one.

**Elapsed wall-clock alone is not evidence that a run is stuck.** A run ends for budget when the base window has elapsed without recent progress, or at the hard ceiling, and the result says which. Before ending for lack of progress, supervisors take fresh snapshots, which can extend execution only under the ceiling. After expiry, observation, cancellation, saving, and cleanup share one 60-second finishing deadline across retries and Continue-As-New and cannot start another turn or publication. Incomplete saving or cleanup retains confirmed results and reports the gap; a lost reply never authorizes repeating an artifact write or replacing a confirmed result. A completed run keeps its success when finishing saves its work and publication was omitted or `none`.

Progress is observed, never inferred from time. The supervisor publishes the newest of three signals as `last_log_at`: runtime stdout/stderr, the newest meaningful file mtime in the workspace, and cumulative process-tree CPU time. No single signal suffices: a print-mode CLI is silent until its turn completes, and a test suite may write only to ignored directories for tens of minutes. CPU time covers both while exposing a process blocked on a dead socket, and being cumulative, short-lived child processes never read as stalled. A livelock reads as progress and is contained by the ceiling. The watchdog uses the same observation, so the two cannot disagree.

Resources that must outlive the run, such as credentials and broker sockets, are sized from the ceiling plus a launch allowance. An Activity `ScheduleToClose` uses the ceiling only when the workflow can re-evaluate the budget meanwhile; otherwise it uses the base window, or a run that never progresses could hold its provider slot for the full ceiling.

---

## 16. Retry, replay, and reconciliation

### 16.1 Retry and continuation

An Activity retry reuses the canonical request and idempotency key and inspects durable state before any side effect. Credential identity includes the AgentRun run ID and admission epoch while capacity stays owned by the child workflow ID, so a reset starts a new epoch without reusing cleaned credential handles; cleanup tombstones never authorize reactivation.

An interrupted generic host allocation with no provider session keeps its fenced cleanup owner. Once cleanup is attested `cleaned`, the owner may return an `agent-admission-recovery/v1` receipt binding plan, epoch, binding, and attestation; the workflow validates it and re-enters bounded capacity re-admission with the original request, workspace, provider, and model. The receipt is the persisted attempt result, so a lost acknowledgement repeats no cleanup; it never means task success, and a missing, stale, or cross-attempt receipt authorizes nothing. Histories without this receipt keep their recorded behavior, so replay never reads old cleanup hints or error strings as authority.

Direct managed-session state is written through a monotonic revision compare-and-swap boundary, and a turn is admitted under the state lock through persistence of its turn id, so concurrent controls cannot create an untracked turn. A superseded write fails as a locator mismatch and the caller reloads before retrying; observers never roll state back.

Terminal-contract continuation is semantic recovery, not an Activity retry. It reuses the immutable Skill, profile, policy, and workspace, carries a bounded instruction naming the missing evidence, and records each attempt. Same-session continuation is preferred; a one-shot managed lane may relaunch over the same workspace. No continuation silently creates a fresh checkout or switches source authority.

### 16.2 Replay, rerun, and reconciliation

Workflow command changes use Temporal patch markers so in-flight histories replay their recorded path, and resets keep dynamic remediation child identities from the recorded policy-compilation run identity. A rerun reuses the original Skill and policy/profile snapshots; re-resolution is an explicit action.

Each lane reconciles its own side effects, and none silently creates replacement authority while the original may still be active. Generic host reclamation requires confirmed closure of the exact Temporal owner, never age alone. When direct-runtime reconciliation confirms a lost PID (`MANAGED_PROCESS_LOST_DURING_RECONCILIATION`), a one-shot lane may make one replacement attempt with the same request, profile, idempotency key, and workspace after inspecting side effects; a second loss is terminal and keeps the workspace for recovery.

---

## 17. Checkpoint capability layers

`session_state_checkpoint`, `step_workspace_checkpoint_capture`, and `step_workspace_checkpoint_restore` stay distinct capabilities ([Step Executions and Checkpointing](../Steps/StepExecutionsAndCheckpointing.md#8-checkpoints)). An admitted capability snapshot freezes three planes: session continuity (owned by Omnigent), repository workspace (owned by MoonMind), and host realization. An `external_state_ref` proves session continuity only and cannot satisfy workspace restore, and recovery uses the snapshot admitted with the run, not one rewritten later.

Restore assigns files to the runtime identity because archive ownership is not authority. It keeps executable bits so scripts run and unchanged candidates stay clean, makes regular files owner-only, strips privilege bits and imported hooks, keeps contained relative symlinks as text, and aborts before readiness on escaping links or cycles. A save may carry an auxiliary `repository-worktree-state/v1` observation; the issue recovery owner combines it with fenced cleanup and fresh remote evidence before releasing a no-work claim, and alone it grants nothing.

Checkpoint identity holds refs and generations, never credentials or daemon paths. Recovery uses live reattach only while the original authority, host, session, and first-message evidence remain valid, and otherwise cold restore ([Omnigent Adapter](../Omnigent/OmnigentAdapter.md#12-recovery-and-checkpoints)). A branch receives independent authority and never shares the original OAuth lease; its single durable owner validates source, lineage, git binding, and credential generation before any side effect ([Checkpoint Branch System](../Workflows/CheckpointBranchSystem.md)).

---

## 18. Error and rate-limit behavior

Diagnostics keep stable classes and name the useful retry, reroute, reconnect, cleanup, or operator action. Profile and credential failures fail closed; a missing host registration or harness capability is an integration failure, never a reason to pick another host; 429/quota evidence updates scope cooldown; cleanup failure stays visible and may hold capacity; ambiguous first-message or session state blocks duplicate side effects; policy denial records the policy version and rationale; and provider output is redacted before persistence, and before truncation for direct Codex diagnostics.

---

## 19. Conformance evidence

Deterministic CI and credentialed live evidence are separate gates. CI proves schema, idempotency, lifecycle ordering, fake-server protocol, artifact structure, cleanup, redaction, and replay without claiming real credentials. Live conformance runs `tools/run_omnigent_live_conformance.py` under [Conformance and Live Smoke](../Omnigent/ConformanceAndLiveSmoke.md); a test backend or bare success boolean is never live proof.

---

## 20. Security invariants

- Workflow payloads carry refs and policy choices, not credentials or daemon authority.
- Mutable OAuth profiles have one active consumer across every substrate and maintenance operation.
- Runtime, host registration, artifact access, and provider OAuth credentials are distinct authorities.
- No adapter silently substitutes profiles, credentials, models, networks, host modes, images, or weaker runtime policy.
- Cleanup is idempotent and removes only matching run/lease-owned resources, and provider capacity is released only after the credential consumer is stopped or safely reconciled.

---

## 21. Acceptance contract

A Step can start one `MoonMind.AgentRun` in any supported lane and receive the same canonical status, result, artifact, cancellation, retry, and checkpoint semantics without provider-specific workflow logic.
