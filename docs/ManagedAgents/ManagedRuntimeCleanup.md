# Managed Runtime Cleanup Model

- **Document Class:** Canonical declarative
- **Owners:** MoonMind Platform
- **Audience:** Contributors, operators, runtime authors, and infrastructure maintainers
- **Purpose:** Declarative cleanup design for managed-runtime resources, including managed-session orphan reaping and automatic retained workspace/artifact cleanup.

**Related:**

- [`docs/ManagedAgents/ManagedAgentArchitecture.md`](./ManagedAgentArchitecture.md)
- [`docs/ManagedAgents/DockerBackendService.md`](./DockerBackendService.md)
- [`docs/ManagedAgents/CodexManagedSessionPlane.md`](./CodexManagedSessionPlane.md)
- [`docs/ManagedAgents/CodexCliManagedSessions.md`](./CodexCliManagedSessions.md)
- [`docs/Observability/LiveLogs.md`](../Observability/LiveLogs.md)
- [`docs/Temporal/ManagedAndExternalAgentExecutionModel.md`](../Temporal/ManagedAndExternalAgentExecutionModel.md)

---

## 1. Summary

MoonMind has several cleanup paths today, but they do not share one declarative model:

- managed-session termination removes live runtime resources for one session;
- managed-run supervision cleans short-lived launcher support files;
- managed-session reconciliation reaps orphaned agent containers and resources left
  by pre-cutover sidecar sessions;
- run and session stores keep JSON records and expose active-record views;
- managed-runtime workspaces and artifact directories under `/work/agent_jobs` are automatically retained and expired according to the policies in this document.

The desired model is a **declarative cleanup catalog**: each resource class declares its owner, durable truth source, terminal states, retention policy, deletion gates, deletion authority, and observability. Cleanup implementations reconcile that catalog instead of embedding unrelated deletion rules in hot lifecycle paths.

The **managed runtime workspace janitor** removes old terminal workspaces, session roots, and artifact directories after configurable retention windows. Run/session JSON records remain indefinitely unless record retention is explicitly configured. Active sessions, active runs, and recent workflow-shared checkouts remain protected.

---

## 2. Scope and non-goals

### 2.1 In scope

This document covers managed-runtime cleanup resources under the managed-agent subsystem:

- managed run process launcher support files,
- managed session containers,
- pre-cutover managed session Docker sidecar containers,
- pre-cutover managed session Docker socket and graph volumes,
- pre-cutover managed session Docker config files,
- workspace-local skill projections,
- managed runtime workspace roots,
- managed runtime session roots,
- managed runtime artifact directories,
- managed run JSON records,
- managed session JSON records.

### 2.2 Out of scope

This document does not define retention for unrelated MoonMind state, such as:

- database execution records,
- Temporal workflow histories,
- long-term artifact service retention outside the managed runtime local filesystem,
- provider-profile credentials and OAuth auth volumes,
- memory indexes,
- deployment desired-state files,
- application logs outside the managed-runtime workspace root. Compose bounds
  each application service's container log to three 50 MB files instead.

Those systems may adopt the same cleanup-catalog shape later, but they remain separate ownership domains.

---

## 3. Design goals

1. **Declarative resource ownership.** Every cleanable resource class must state who owns it and what durable truth determines whether it is live.
2. **Terminal-state awareness.** Durable workspaces and artifacts are never deleted solely because their filesystem mtime is old.
3. **Shared-checkout protection.** A workflow/correlation-key workspace can be shared by multiple child runs; it must survive until every owner is terminal and past retention.
4. **Hot-path restraint.** Session termination and run completion should clean live runtime resources, not perform broad retained-state garbage collection.
5. **Protective working default.** Retained-state cleanup runs automatically and destructively after retention; dry-run remains an explicit diagnostic override with actionable skip reasons.
6. **Fail closed.** Missing stores, corrupt records, unsafe paths, symlinks, and ambiguous ownership must prevent deletion. Candidate discovery opens cleanup roots without following links; quarantine rename and deletion use the same pinned parent descriptor. Failed recursive cleanup gets one bounded cleanup attempt through that descriptor and still reports the original failure. If recovery also fails, remaining quarantine contents are preserved with a diagnostic identifying the quarantine and retry error.
7. **Idempotent operations.** Cleanup may run repeatedly and concurrently with lifecycle reconciliation without corrupting active execution state.
8. **Operator visibility.** Each cleanup pass should report scanned, eligible, skipped, deleted, errored, and dry-run counts.

---

## 4. Durable truth sources

Cleanup decisions must be derived from durable truth sources in this priority order:

1. **Temporal workflow ownership** when deciding whether a non-terminal session record is stale.
2. **ManagedSessionStore JSON records** for managed session status and session-level paths.
3. **ManagedRunStore JSON records** for managed run status, workflow ownership, workspace paths, and artifact refs.
4. **Docker labels and active mounts** for live container and volume security gates.
5. **Canonical filesystem layout** for candidate discovery and path confinement.
6. **Filesystem timestamps** only as an age signal after ownership has been resolved.

Filesystem age alone is never enough to delete a workspace, artifact directory, or record.

---

## 5. Cleanup systems present today

| System | Trigger | Resources cleaned | Durable truth | Current boundary |
|---|---|---|---|---|
| Managed session termination | Explicit session control action | Session container, skill projections, and any pre-cutover sidecar resources recorded for that session | Session locator and `ManagedSessionStore` record | Per-session live resource cleanup only |
| Managed run supervisor cleanup | Run cancel, process exit, startup reconciliation | Launcher support files and deferred runtime files | `ManagedRunStore` active records plus supervised process state | Does not remove durable workspace roots |
| Managed-session orphan reaping | `MoonMind.ManagedSessionReconcile` schedule | Orphaned session containers and pre-cutover sidecar graph/socket volumes | Active session records, Docker labels, Temporal owner status, grace windows | Does not remove `/work/agent_jobs` workspaces or artifact directories |
| Run/session store active reconciliation | Store list-active calls | Active-record discovery and stale-process/session marking | JSON record status fields | No retention delete pass |
| Workspace janitor | Hourly operational workflow | Old terminal workspace roots, session roots, artifact dirs, and optionally old JSON records | All run/session records plus canonical paths and live Docker protection gates | Bounded retained-state cleanup system |

---

## 6. Declarative cleanup catalog

MoonMind should model cleanup as resource classes. The examples below are normative for ownership and deletion-protection semantics; implementation may use Python dataclasses or plain configuration instead of literal YAML.

### 6.1 Managed session container

```yaml
kind: CleanupResourceClass
name: managed-session.container
ownerPlane: managed-session-controller
lifecycle: live-runtime
candidateSource:
  dockerLabels:
    moonmind.session_id: required
truthSource:
  store: ManagedSessionStore
  temporalOwnerStatus: required for terminal records
  activePredicate: status not in [terminated, degraded, failed]
eligibility:
  deleteWhen:
    - session record is absent, or both the record and Temporal owner are terminal
    - container age >= MOONMIND_MANAGED_SESSION_REAP_GRACE_SECONDS
  forceTerminalWhen:
    - session record is active
    - Temporal owner workflow is terminal
    - or ready session has no activeTurnId beyond max age
safety:
  failClosedWhenStoreUnavailable: true
  failClosedWhenTerminalOwnerStatusUnavailable: true
  skipWhenSessionActive: true
  skipWhenYoungerThanGrace: true
deletionAuthority: DockerCodexManagedSessionController.reap_orphan_session_containers
schedule: MoonMind.ManagedSessionReconcile
observability:
  counters:
    - scanned_containers
    - reaped_containers
    - skipped_active
    - skipped_recent
    - forced_stale
```

### 6.2 Pre-cutover managed session Docker sidecar volumes

Nothing creates sidecars or their volumes any more. This resource class, the
terminate-time sidecar removal, and the nested-daemon image prune in
`tools/cleanup-docker-space.sh` exist only to retire leftovers from sessions that
started before the Docker Backend Service cutover. Remove them once supported
hosts hold no `moonmind.kind=session-docker-sidecar` containers and reconcile's
`scanned_volumes` stays at zero.

```yaml
kind: CleanupResourceClass
name: managed-session.sidecar-volume
ownerPlane: managed-session-controller
lifecycle: live-runtime
candidateSource:
  dockerVolumes:
    names: session socket/graph volume names
truthSource:
  store: ManagedSessionStore
  dockerActiveMounts: true
eligibility:
  deleteWhen:
    - volume session id is not active
    - volume is not mounted by an active container
    - volume age >= MOONMIND_MANAGED_SESSION_REAP_GRACE_SECONDS
safety:
  skipWhenActiveMountExists: true
  skipWhenSessionActive: true
  skipWhenCreatedAtUnknown: true
  skipWhenYoungerThanGrace: true
deletionAuthority: DockerCodexManagedSessionController._reap_orphan_sidecar_volumes
schedule: MoonMind.ManagedSessionReconcile
observability:
  counters:
    - scanned_volumes
    - reaped_volumes
    - skipped_active_volumes
    - skipped_recent_volumes
```

### 6.3 Managed run launcher support files

```yaml
kind: CleanupResourceClass
name: managed-run.launcher-support-file
ownerPlane: managed-run-supervisor
lifecycle: process-runtime
candidateSource:
  supervisorMemory:
    cleanupPaths: true
    deferredCleanupPaths: true
truthSource:
  processSupervisor: true
  store: ManagedRunStore
eligibility:
  deleteWhen:
    - run process is canceled, exited, or lost during reconcile
safety:
  bestEffort: true
  ignoreMissingPaths: true
  scopeToRegisteredCleanupPathsOnly: true
deletionAuthority: ManagedRunSupervisor._cleanup_runtime_files
schedule: run lifecycle and supervisor startup reconcile
```

### 6.4 Workspace-local skill projections

```yaml
kind: CleanupResourceClass
name: managed-session.skill-projection
ownerPlane: managed-session-controller
lifecycle: session-runtime
candidateSource:
  sessionRecord:
    workspacePath: required
truthSource:
  store: ManagedSessionStore
eligibility:
  deleteWhen:
    - terminate_session runs
    - session record is terminal or being terminated
safety:
  scopeToOwnedRootsOnly: true
  bestEffort: true
deletionAuthority: DockerCodexManagedSessionController._cleanup_skill_projections_for_session
schedule: terminate_session
```

### 6.5 Managed runtime workspace root

```yaml
kind: CleanupResourceClass
name: managed-runtime.workspace-root
ownerPlane: managed-runtime-workspace-janitor
lifecycle: retained-state
candidateSource:
  filesystem:
    roots:
      - ${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/workspaces/*
      - ${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/${agent_run_id}
truthSource:
  stores:
    - ManagedRunStore
    - ManagedSessionStore
  dockerActiveContainers: true
eligibility:
  deleteWhen:
    - every referencing run is terminal
    - every referencing session is terminal
    - no referencing record has activeTurnId
    - newest owner activity is older than workspace retention
    - no live Docker container or volume references the session/workspace
safety:
  dryRunDefault: false
  canonicalPathOnly: true
  skipSymlinks: true
  skipWhenAnyOwnerActive: true
  skipWhenAnyOwnerRecent: true
  skipWhenOwnershipAmbiguous: true
  rescanBeforeDelete: true
  deletionLockRequired: true
deletionAuthority: ManagedRuntimeWorkspaceJanitor
schedule: MoonMind.ManagedRuntimeWorkspaceCleanup
```

Sandbox, Omnigent and container-job activities materialize workspaces in the
shared sandbox store. Those workspaces have no run/session record; the owner
record written beside them names the materializing workflow:

```yaml
kind: CleanupResourceClass
name: managed-runtime.sandbox-workspace
ownerPlane: managed-runtime-workspace-janitor
lifecycle: retained-state
candidateSource:
  filesystem:
    roots:
      - ${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/temporal_sandbox/<workspace_id>
truthSource:
  stores:
    - SandboxWorkspaceRecordStore (temporal_sandbox/.workspace_records)
  temporalWorkflowStatus: true
  dockerActiveContainers: true
eligibility:
  deleteWhen:
    - Temporal reports the owner workflow closed (or no longer retains its history)
    - every unexpired existing-workspace claim belongs to a closed workflow
    - newest activity (owner close time, record files, path mtime) is older than workspace retention, or than grace under critical storage pressure once a current verified save exists
    - no live container mounts the workspace path or its volume subpath
    - no unsaved-work marker without a newer verified save records a failed required save
  deleteWith:
    - the owner record, materialization/readiness/unsaved markers and claim directory
safety:
  skipWhenOwnerOpenOrUnknown: true
  skipWhenOwnerRecordMissing: true
  skipWhenOwnerRecordUnreadable: true
  storeIsNeverACandidate: true
  rescanBeforeDelete: true
  claimsLockedAcrossFinalCheckAndRemoval: true
deletionAuthority: ManagedRuntimeWorkspaceJanitor
schedule: MoonMind.ManagedRuntimeWorkspaceCleanup
```

A failed or unavailable Temporal lookup, for the whole pass or for one
workflow, keeps every affected workspace and is reported as a pass error.
New claims record the workflow actually using the workspace, so a running
reader of a closed owner's workspace keeps it. Legacy claims without verified
reader identity remain protected until expiry. The janitor holds grant
admission's process- and thread-safe filesystem lock across its final
claim check, the move into quarantine and the record removal. The lock inode
lives outside the removed records; grant admission rechecks that the workspace
still exists while holding it, so a late claim cannot reopen deleted content. Owner close
time, not workspace creation, starts the retention window, so a long-running
workflow keeps its checkout for the full window.

When a required save fails, the generic Omnigent realizer still stops the host
and releases credentials and provider capacity, but first records an
unsaved-work marker (`<workspace_id>.unsaved.json`) beside the owner record and
an identical `saveDeferred` runtime-binding receipt. The workspace is then the
only copy of the work (`locally_retained_but_unsaved`). The janitor classifies
it `protected_unsaved`, including in its rescan and under the claims lock,
until the marker is cleared or a newer verified save exists. The marker's
`retainUntil`, fixed at the first failure, is reported but is not a save. A
binding the janitor recovers stays `cleanup_pending` while it retries the save
each pass, reporting `OMNIGENT_WORKSPACE_SAVE_DEFERRED`, the original cause and the
workspace path. If the marker cannot be written, cleanup stays pending.
When a full or unreachable artifact store stops a running turn, the attempt reports `OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE` with
`retry_step_execution`: the parent's after-execution checkpoint capture waits
for storage, and only that step restarts, from the captured workspace. A
finished turn never restarts, which would bill it again: its save waits up to
75 minutes for storage, then the step stops with `do_not_retry` and this marker
keeps the workspace.

Storage is critical at the percent watermark or below the available-bytes free
floor; percent excludes reserved blocks, so it can miss a nearly full disk. The
janitor then evicts saved sandbox workspaces oldest first, within the byte
budget, until usage is below the watermark and available bytes reach the free
target, or reports what protected each remaining workspace. Only a verified stopped-boundary save writes
`<workspace_id>.saved.json`; writable launch or reuse removes it, and later
owner-record, readiness or claim changes invalidate it. A missing unsaved marker
proves nothing. A canonical terminal sandbox with current, valid saved-v1
evidence receives the separate saved-terminal retention window. Ordinary
retention remains for other workspaces and run/session roots. The rescan and
claims-lock check revalidate save proof and eligibility before early deletion.

### 6.6 Managed runtime artifact directory

```yaml
kind: CleanupResourceClass
name: managed-runtime.artifact-dir
ownerPlane: managed-runtime-workspace-janitor
lifecycle: retained-state
candidateSource:
  filesystem:
    root: normalized_managed_runtime_artifact_root()/*
truthSource:
  stores:
    - ManagedRunStore artifact refs
    - ManagedSessionStore artifact refs
eligibility:
  deleteWhen:
    - all referencing runs/sessions are terminal
    - artifact retention window has elapsed
safety:
  defaultRetentionDays: 7
  preserveActiveOwners: true
  dryRunDefault: false
deletionAuthority: ManagedRuntimeWorkspaceJanitor
schedule: MoonMind.ManagedRuntimeWorkspaceCleanup
```

### 6.7 Managed run/session JSON records

```yaml
kind: CleanupResourceClass
name: managed-runtime.record
ownerPlane: managed-runtime-workspace-janitor
lifecycle: retained-metadata
candidateSource:
  filesystem:
    roots:
      - ${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/managed_runs/*.json
      - ${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/managed_sessions/*.json
truthSource:
  self: JSON status and timestamps
eligibility:
  deleteWhen:
    - record is terminal
    - record retention window has elapsed
    - referenced workspace/artifacts were already deleted or intentionally retained elsewhere
safety:
  deleteAfterWorkspaceAndArtifactPasses: true
  optionalFeature: true
  dryRunDefault: false
deletionAuthority: ManagedRuntimeWorkspaceJanitor
schedule: MoonMind.ManagedRuntimeWorkspaceCleanup
```

---

## 7. Existing managed-session orphan reaping

Managed-session orphan reaping is a **live-runtime cleanup** path. It must stay focused on leaked Docker resources, not retained workspace deletion.

### 7.1 Schedule

The recurring workflow is:

```text
MoonMind.ManagedSessionReconcile
```

The schedule should continue to run every 10 minutes by default. Its activity resolves to `agent_runtime.reconcile_managed_sessions` and performs bounded reconciliation work.

### 7.2 Eligibility model

A managed-session container is eligible for orphan reaping when:

1. it carries the managed-session Docker labels required for ownership discovery;
2. its session record is absent, both its session record and Temporal owner are
   terminal, or its active record was proven stale;
3. it is older than the configured grace window unless it is being force-reaped as stale;
4. the session store was readable for the pass;
5. a terminal session record is protected when Temporal owner status is
   non-terminal or unavailable.

A pre-cutover sidecar volume is eligible when:

1. it is a managed-session sidecar graph/socket volume;
2. its session id is not active;
3. the volume is not mounted by any active Docker container;
4. its create timestamp is known;
5. it is older than the configured grace window.

### 7.3 Stale active record handling

If a non-terminal session record points at an owning workflow that has reached a terminal Temporal status, reconcile may mark the session terminated and then reap its containers and any recorded pre-cutover sidecar volumes.

As a final guardrail, an old `ready` session without `activeTurnId` may be force-marked terminal after the max-age window. This is a live-runtime leak guard, not a workspace retention policy.

### 7.4 Existing reaper configuration

| Env var | Default | Meaning |
|---|---:|---|
| `MOONMIND_MANAGED_SESSION_REAP_ENABLED` | `1` | Enables orphan reaping. Falsey values disable it. |
| `MOONMIND_MANAGED_SESSION_REAP_GRACE_SECONDS` | `900` | Minimum age before an orphan container or pre-cutover sidecar volume is eligible. |
| `MOONMIND_MANAGED_SESSION_REAP_MAX_AGE_SECONDS` | `172800` | Maximum age for stale `ready` active-store sessions with no active turn. Falsey disables this guardrail. |

### 7.5 Non-goal

The orphan reaper must not delete:

- `/work/agent_jobs/workspaces/*`,
- `/work/agent_jobs/<agent_run_id>` session roots,
- `/work/agent_jobs/artifacts/*`,
- managed run JSON records,
- managed session JSON records.

Those are retained-state cleanup resources and belong to the workspace janitor.

---

## 8. Managed runtime workspace janitor

The workspace janitor is a **retained-state cleanup** system. It removes old durable local runtime state after every known owner is terminal and after retention windows have elapsed.

### 8.1 Workflow and activity

Workflow:

```text
MoonMind.ManagedRuntimeWorkspaceCleanup
```

Activity:

```text
agent_runtime.cleanup_managed_runtime_files
```

Default schedule:

- hourly (`0 * * * *` in UTC), so a backlog continues converging without manual triggering;
- overlap mode `skip`;
- catchup mode `last`;
- enabled whenever `MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED` is true;
- destructive after retention unless dry-run is explicitly enabled.

The same operational workflow coordinates adjacent storage owners after the
workspace pass: age-bounded Docker image/build-cache expiry runs at
the trusted agent-runtime boundary on every hourly pass, and the artifact service's lifecycle
Activity expires and hard-deletes blobs, then reclaims tombstone metadata after
its retention horizon, under its own retention policy. These operations do not move their classification or deletion
semantics into the workspace janitor. Failure in either adjacent owner is
reported as degraded maintenance and retried by the next hourly run; it does not
erase a successful workspace result.

Unused untagged images older than 24 hours, build cache unused for 24 hours,
anonymous volumes no container references, and unused cache volumes labeled
`moonmind.cache_owner` expire on every pass, even below the filesystem high
watermark. Docker Desktop's sparse VM disk can report available capacity while
the Mac's backing filesystem is full, so that reading must not disable routine
expiry. The trusted worker measures both the workspace filesystem and the
existing read-only deployment project bind (when configured). Results report
total and free bytes for both, the limiting filesystem, and an explicit
unavailable host observation rather than substituting the guest reading.
Host warning and critical watermarks default to 90% and 95% usage
(`MOONMIND_DOCKER_HOST_STORAGE_HIGH_WATERMARK_PERCENT` and
`MOONMIND_DOCKER_HOST_STORAGE_CRITICAL_WATERMARK_PERCENT`). Workspace
admission uses the existing critical watermark and 10 GiB free floor.
New issue searches wait before acquiring a claim, new host leases wait before
launch, and new container jobs wait before image acquisition. Existing lease
owners, recovery, saves, and maintenance remain eligible. Rechecks use existing
durable capacity wait boundaries; a search that exhausts its storage wait can
be tried again at the next occurrence without consuming an issue attempt. Superseded digest-pinned releases are untagged and expire routinely.
Routine expiry keeps tagged images, because Docker ages an image from its build
time, not its last use. If workspace usage is still critical once that MoonMind-owned
waste is gone, the existing escalation removes every other unused image and
all unused cache. Host-only critical pressure does not introduce blanket
tagged-image pruning.
Images the current configuration launches (Host Class images and declared
container-job image sources) are never pruned, since that only forces a re-pull
under the same pressure. Docker has no image pin, so a never-started
`moonmind.kind=image-retention-hold` container references each one until it is
no longer configured, and image prunes wait until every hold exists. Holds are
labeled with the deployment's `MOONMIND_DEPLOYMENT_PROJECT_NAME`, and each
deployment on a shared daemon releases only its own. Docker
protects container-referenced images and active build cache. Unreferenced
anonymous volumes cannot be reattached, and owner-labeled cache volumes were
keyed by execution-scoped job principal, so no job mounts them again; other
named volumes, including deployment data, current caches and builder state, are
never pruned. Explicit image/cache age settings and the Docker-maintenance
opt-out remain deployment-owned.

Docker-container Buildx builders keep a separate cache in their state volumes.
The hourly pass discovers running builders through Docker rather than relying
on the operator's local Buildx configuration. It verifies the builder name,
`buildkitd` entrypoint, and matching `/var/lib/buildkit` state-volume mount before
running `buildctl prune --all --keep-duration 24h` (using the configured cache
age). This removes unused cache through BuildKit's own API, preserving active
builds, the builder container, and its state volume. Stopped builders are not
started for maintenance. Discovery or pruning failures remain visible in the
maintenance result and do not suppress the other cleanup operations.

This should be separate from `MoonMind.ManagedSessionReconcile` so broad filesystem deletion cannot slow or destabilize live session leak cleanup.

### 8.2 Required store APIs

The janitor needs complete terminal-state visibility. Add store methods rather than overloading active-only reconciliation APIs:

```python
class ManagedRunStore:
    def iter_all(self) -> Iterable[ManagedRunRecord]: ...
    def delete(self, run_id: str) -> None: ...

class ManagedSessionStore:
    def iter_all(self) -> Iterable[CodexManagedSessionRecord]: ...
    def delete(self, session_id: str) -> None: ...
```

`list_active()` should remain active-reconciliation focused.

### 8.3 Candidate roots

The janitor may discover candidates only under canonical managed-runtime roots:

```text
${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/workspaces/<workspace_key>
${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/temporal_sandbox/<workspace_id>
${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/<agent_run_id>
normalized_managed_runtime_artifact_root()/<job_id>
${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/managed_runs/<run_id>.json
${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}/managed_sessions/<session_id>.json
```

A candidate path outside those roots is unsafe and must be skipped.

Artifact roots must be normalized before scanning. The janitor must use the same normalization semantics as `managed_runtime_artifact_root()`: when `MOONMIND_AGENT_RUNTIME_ARTIFACTS` is unset, blank, or set to the agent-jobs root such as `/work/agent_jobs`, the artifact candidate root is `/work/agent_jobs/artifacts`. The janitor must never scan `/work/agent_jobs/*` as artifact directories.

### 8.4 Ownership grouping

The janitor must group records by **ownership root**, not only by run id.

Examples:

- `/work/agent_jobs/workspaces/mm:workflow-123/repo` belongs to `/work/agent_jobs/workspaces/mm:workflow-123`.
- `/work/agent_jobs/workspaces/resolver:abc/repo` belongs to `/work/agent_jobs/workspaces/resolver:abc`.
- `/work/agent_jobs/<agent_run_id>/repo` belongs to `/work/agent_jobs/<agent_run_id>`.
- `/work/agent_jobs/<agent_run_id>/session` belongs to `/work/agent_jobs/<agent_run_id>`.
- `/work/agent_jobs/<agent_run_id>/artifacts` belongs to `/work/agent_jobs/<agent_run_id>`.
- `/work/agent_jobs/temporal_sandbox/<workspace_id>/repo` belongs to `/work/agent_jobs/temporal_sandbox/<workspace_id>`.

The `workspaces` and `temporal_sandbox` stores are never ownership roots themselves. The workspace root is eligible only when every run/session that maps to that ownership root is terminal and past retention, and, for a sandbox workspace, its owner workflow and claim holders are closed.

### 8.5 Terminal states

Managed run terminal states:

```text
completed
failed
canceled
timed_out
```

Managed session terminal states:

```text
terminated
degraded
failed
```

All other states are active or ambiguous for deletion purposes.

### 8.6 Retention windows

Defaults:

| Resource | Default retention | Reason |
|---|---:|---|
| Saved terminal sandbox workspaces | 3 days | Reclaims saved checkout/build state without waiting for disk pressure. |
| Other workspace/session roots | 7 days | Keeps recent debugging state without assuming save success. |
| Artifact directories | 7 days | Keeps a week of completed-workflow troubleshooting data with ownership protection. |
| Run/session JSON records | Disabled | Records are small and useful for audit/debugging; deletion is opt-in. |
| Grace window | 1 hour | Avoid racing newly completed runs or just-written records. |

### 8.7 Configuration

The API and agent-runtime worker receive the same effective values. The API reconciles the Temporal schedule to `JANITOR_ENABLED` on every startup; manual Temporal pause state is not configuration authority and does not survive reconciliation. Persist an opt-out with `JANITOR_ENABLED=false`.

Environment variables:

| Env var | Default | Meaning |
|---|---:|---|
| `MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED` | `true` | Enables both the retained-state activity and recurring schedule. `false` disables the activity and pauses the schedule. |
| `MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN` | `false` | When `true`, leaves the schedule active and reports eligible deletes without deleting. |
| `MOONMIND_MANAGED_RUNTIME_WORKSPACE_RETENTION_DAYS` | `7` | Other workspace/session-root retention. |
| `MOONMIND_MANAGED_RUNTIME_SAVED_TERMINAL_WORKSPACE_RETENTION_DAYS` | `3` | Retention for terminal sandbox workspaces with current saved-v1 proof; can be increased. |
| `MOONMIND_MANAGED_RUNTIME_ARTIFACT_RETENTION_DAYS` | `7` | Local managed-runtime artifact retention. |
| `MOONMIND_MANAGED_RUNTIME_RECORD_RETENTION_DAYS` | unset | Optional run/session JSON record retention; unset means no record deletion. |
| `MOONMIND_MANAGED_RUNTIME_JANITOR_GRACE_SECONDS` | `3600` | Minimum delay after newest owner activity before deletion. |
| `MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_PATHS` | `100` | Per-pass deletion cap. Hourly repetition lets larger backlogs converge. |
| `MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_BYTES` | unset | Optional per-pass estimated byte cap. |
| `MOONMIND_MANAGED_RUNTIME_JANITOR_LOCK_PATH` | `/work/agent_jobs/.janitor.lock` | Process-level janitor lock. |
| `MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT` | `90` | Usage at which sandbox workspaces with a current verified save lose remaining retention; shared with Docker maintenance. |
| `MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_FLOOR_BYTES` | `10737418240` | Available bytes below which the same eviction starts; `0` disables it. |
| `MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_TARGET_BYTES` | `21474836480` | Available bytes that eviction restores; at least the floor. |

### 8.7.1 Upgrade behavior

An installation without explicit janitor settings adopts enabled, non-dry-run cleanup on upgrade. Startup also enables a schedule that was created paused solely under the former default. The first and every later pass remain bounded by the path and optional byte budgets.

Before upgrading, operators may set `MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN=true` to inspect candidates. Operators requiring indefinite local retention must set `MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED=false`. Otherwise, positively saved terminal sandbox workspaces older than 3 days and other eligible workspaces/artifact directories older than 7 days may be deleted after startup. Check the hourly receipt for `savedTerminalWorkspaceRetentionDays`, `workspaceProtections` (counts by reason), deletion counts, and `availableBytesBefore`/ `availableBytesAfter` (measured across the whole pass, not pressure estimates). The `resource.workspace.deleted_saved_terminal_early` and `bytes.workspace.deleted_saved_terminal_early` metrics count completed normal deletions initially selected before ordinary expiry under the shorter window and revalidated before deletion, not ordinary expiry or pressure eviction. Verify protected work remains and worker health before rolling out more widely. Explicit retention settings are preserved. There is no implicit first-run dry run.

### 8.8 Deletion gates

Before deleting a workspace or artifact root, the janitor must verify all of the following:

1. The janitor is enabled.
2. The candidate path resolves under an allowed canonical root.
3. The candidate path is not a symlink.
4. Both run and session stores were readable.
5. All referencing run records are terminal.
6. All referencing session records are terminal.
7. No referencing record has `activeTurnId`.
8. No live Docker container identity or candidate-scoped active mount references
   the session/workspace. A shared infrastructure mount of the ancestor runtime
   root (for example `agent_workspaces:/work/agent_jobs`) is not per-candidate
   liveness evidence; active MoonMind owner/correlation labels provide that
   evidence.
9. The newest relevant timestamp is older than both retention (none for a
   sandbox workspace with a current verified save under critical storage
   pressure) and grace windows,
   and no unsuperseded unsaved-work marker protects a sandbox workspace.
10. The candidate is still eligible after a second just-before-delete scan.
11. The per-pass path and byte budgets allow deletion.
12. Dry-run mode is disabled.

If any gate fails, the candidate must be skipped with a reason.

### 8.9 Delete protocol

Use a two-phase filesystem protocol:

1. Acquire the janitor lock.
2. Scan stores and filesystem candidates, including exact
   `.gc-<32 lowercase hex digits>-<name>` quarantines left in candidate parents.
   Resume quarantines first without restarting retention; they still obey
   path/symlink checks, fresh Docker protection for both their original and
   quarantine paths, dry-run mode, and the shared path/byte deletion budgets.
   Include resumed deletion and protection decisions in the pass result.
3. Build ownership groups.
4. Classify candidates as protected, eligible, skipped, or errored.
5. Re-load records and re-check live Docker state immediately before delete.
   Report Temporal lookup failures during this rescan as pass errors too.
6. Rename the candidate to a quarantine path such as `.gc-<uuid>-<name>` in the same parent.
7. Delete the quarantine path best-effort.
8. Emit structured pass results.

The rename step narrows races: a newly launched run will recreate or use the canonical path, not a partially deleted tree.
If recursive deletion raises a filesystem error, the janitor makes one more
best-effort descriptor-safe attempt on that quarantine name before releasing
the parent descriptor. It reports the original error even if recovery succeeds.
A failed retry logs the quarantine path and retry error while preserving any
remaining contents. Recovery never renames over or deletes a recreated canonical
workspace, and never follows a replaced parent or quarantine symlink.
An owner record can outlive its workspace path. An already absent candidate is
reported separately and does not consume the path or byte deletion budget.
The second scan obtains fresh Docker references for each deletion. If a
container disappears between Docker listing and inspection, the scan retries
with a new list; if it still cannot establish a complete view, deletion fails
closed. Canonical path and symlink checks are repeated immediately before
deletion.

### 8.10 Result shape

`ManagedRuntimeCleanupResult` counts scanned, protected, eligible, deleted
and skipped roots by reason and estimated deleted bytes. Under storage
pressure it adds evictions, usage percent and available bytes before and
after, the free target, and, when unmet, the protections that kept workspaces.
The Temporal-facing result contains aggregate counters, bounded errors, and
bounded candidate/deletion samples only. The janitor may retain complete
per-candidate decisions in process while calculating the summary, but it must
not serialize that unbounded list into Activity results, Workflow results, or a
later scheduled run's `lastCompletionResult`.

The retained-state filesystem pass runs off the agent-runtime worker's async
event loop. The Activity owner emits bounded timer-driven heartbeats while that
pass runs so recursive scanning or deletion cannot starve live runtime status,
control, or result Activities that share the worker fleet. Activity cancellation
sets a cooperative stop signal, and the Activity retains ownership until the
janitor thread exits and releases its process lock. Errors are bounded only at
that projection, so the omitted-error count stays accurate.

---

## 9. State and path classification

### 9.1 Candidate classification

Each candidate should receive exactly one final classification:

| Classification | Meaning |
|---|---|
| `already_absent` | A referenced candidate path no longer exists; no deletion budget is spent. |
| `protected_active` | At least one owner is active or has `activeTurnId`. |
| `protected_recent` | All owners are terminal, but retention/grace has not elapsed. |
| `protected_shared` | A shared workspace has at least one recent or active owner. |
| `protected_unsaved` | A required save failed and no newer verified save holds its work. |
| `eligible` | All deletion gates pass, but dry-run may prevent deletion. |
| `deleted` | Candidate was renamed and removed. |
| `skipped_unsafe_path` | Path is outside canonical roots, symlinked, or traversal-like. |
| `skipped_ambiguous_owner` | Ownership cannot be derived safely. |
| `error` | Candidate was safe to consider, but an unexpected error occurred. |

### 9.2 Activity timestamp

Use the newest available timestamp from all owners and the filesystem:

1. run `finished_at`,
2. run `last_heartbeat_at`,
3. run `last_log_at`,
4. run `started_at`,
5. session `updated_at`,
6. session `last_log_at`,
7. session `started_at`,
8. sandbox owner and claim-holder workflow close times,
9. sandbox owner record, marker and claim mtimes,
10. candidate path mtime.

A missing timestamp should make a candidate more conservative, not less.

---

## 10. Observability and operator controls

The cleanup systems should expose:

- per-pass structured logs,
- count metrics by resource class and skip reason,
- dry-run candidate samples,
- delete budget exhaustion counters,
- error counters with safe path identifiers,
- current schedule state in Temporal,
- a way to disable each cleanup system independently.

Operators should be able to answer:

- How many managed-session containers were reaped?
- How many pre-cutover sidecar volumes were reaped?
- How many workspaces are eligible for deletion?
- Why was a specific workspace skipped?
- How much disk would dry-run delete?
- What was actually deleted in the last pass?

---

## 11. Acceptance tests

The implementation should include tests for:

1. old terminal unique workspace is eligible;
2. old terminal workspace is protected when another active run shares it;
3. old terminal workspace is protected when another recent terminal run shares it;
4. active managed session protects its session root;
5. terminal managed session becomes eligible only after retention and grace;
6. orphan reaper continues to delete containers and pre-cutover sidecar volumes but never workspaces;
7. dry-run reports candidates without deleting;
8. corrupt run/session JSON records fail closed for the paths they name, without
   blocking cleanup of every other candidate;
8b. an owner record that no longer satisfies its current model protects the paths
   it names, is reported in the pass result, and is itself reclaimed only once
   those paths are gone;
8c. filesystem cleanup runs off the shared async worker loop, emits bounded
   timer-driven heartbeats without per-path heartbeat traffic, and retains
   Activity ownership through cooperative cancellation until the janitor exits;
9. paths outside `/work/agent_jobs` are skipped;
10. symlink candidates are skipped;
11. precise live Docker owner references and candidate-scoped mounts protect
    otherwise eligible roots, while a shared ancestor mount does not protect
    every retained child;
12. second scan prevents deletion if a new active owner appears;
12b. a newly active Docker reference also prevents deletion, and a missing
    workspace path does not consume deletion budget;
13. delete path and byte budgets stop a pass cleanly;
13b. candidates encountered after the delete-path cap do not receive recursive
   size walks;
14. saved terminal sandboxes default to three days, with other workspace roots and artifact directories retaining seven days;
15. record deletion is disabled when record retention is unset.

---

## 12. Desired-state statement

MoonMind cleanup should converge on this rule:

> Live-runtime cleanup removes leaked containers, volumes, sockets, config, and short-lived support files as soon as they are no longer active. Retained-state cleanup removes workspaces, artifacts, and records only after all durable owners are terminal, retention has elapsed, and canonical path confinement gates pass.

This preserves fast leak cleanup without turning lifecycle paths into broad filesystem garbage collectors, while making bounded ownership-aware retention an operational default and keeping dry-run and opt-out controls explicit.

Cleanup fails closed per owner record, never per pass. One unreadable or
schema-superseded record protects the paths it names and is reported; it must not
stop the janitor from reclaiming unrelated state, because a janitor that reclaims
nothing while reporting success lets the runtime volume fill silently. Every pass
that cannot read a record, or that leaves state protected for that reason, must
surface that condition in its result and logs rather than only in a counter.
