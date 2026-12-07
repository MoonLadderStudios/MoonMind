# Source of Truth and Projection Model

**Project:** MoonMind  
**Doc type:** System architecture / read-model and consistency contract

---

## 1. Purpose

This document defines the **source-of-truth model** for Temporal-managed executions in MoonMind and the role of the app-local **projection layer**.

It exists to answer four questions clearly:

1. Which system is authoritative for execution lifecycle state?
2. What is the role of `TemporalExecutionRecord` and similar app-local rows?
3. How should reads and writes behave?
4. How do we reconcile drift between Temporal, Postgres projections, and compatibility APIs/UI?

This document is a **steady-state contract** defining the target architecture.

---

## 2. Related docs

Primary:

- `docs/Temporal/TemporalArchitecture.md`
- `docs/Temporal/TemporalPlatformFoundation.md`
- `docs/Temporal/WorkflowTypeCatalogAndLifecycle.md`

Adjacent / expected follow-ups:

- `docs/Temporal/VisibilityAndUiQueryModel.md`
- `docs/Temporal/WorkflowExecutionProductModel.md`
- `docs/UI/WorkflowConsoleArchitecture.md`
- `docs/Temporal/WorkflowRunHistoryAndNewRunSemantics.md`

Implementation touchpoints:

- `api_service/api/routers/executions.py`
- `api_service/db/models.py`
- `moonmind/workflows/temporal/service.py`

---

## 3. Scope and non-goals

### 3.1 In scope

This document covers:

- Temporal-managed execution identity and lifecycle truth
- Postgres projection rows used by MoonMind APIs/UI
- consistency and reconciliation rules between Temporal and local projections
- migration posture for `/api/executions` and other compatibility surfaces
- Continue-As-New behavior as it affects projection shape
- degraded-mode behavior when one subsystem is unavailable

### 3.2 Not in scope

This document does **not** define:

- artifact byte storage internals
- worker fleet topology
- direct UI component design
- detailed auth policy beyond ownership invariants
- legacy queue/system persistence internals except where they intersect with compatibility surfaces

---

## 4. Definitions

### 4.1 Temporal source of truth

For a Temporal-managed execution, the canonical runtime truth is the combination of:

- Temporal Workflow Execution identity and history
- Temporal close status / run chain
- Temporal Visibility state used for list/query/count behavior
- workflow-managed Search Attributes and Memo fields

### 4.2 Projection

A **projection** is an app-local read model derived from canonical runtime data.

In the current repository, `TemporalExecutionRecord` is the main projection row for Temporal execution lifecycle APIs and filtering. A projection is allowed to support compatibility APIs, joins, indexing, caching, and degraded-mode reads, but it is **not** the final lifecycle authority since Temporal is the final authority.

### 4.3 Compatibility surface

A compatibility surface is any API or UI path that continues to use MoonMind workflow execution-oriented language or legacy route shape while the underlying execution substrate is Temporal.

Examples include:

- legacy task-named payload fields (they rename in the hard switch)
- transitional system/workflow views
- workflow console list/detail models

### 4.4 Reconciliation

Reconciliation is the process of comparing projection state against Temporal truth and repairing drift.

### 4.5 Ghost row

A **ghost row** is a projection record that appears to represent a running execution even though no authoritative Temporal execution exists for it.

Ghost rows are explicitly disallowed in production architecture.

---

## 5. Architectural stance

### 5.1 Final target stance

For **Temporal-managed work**, MoonMind should treat systems of record as follows:

| Concern | Authoritative system |
| --- | --- |
| workflow existence | Temporal |
| durable execution identity (`workflowId`) | Temporal |
| current run identity (`runId`) | Temporal |
| lifecycle / close status | Temporal |
| list/filter/query state for Temporal-managed work | Temporal Visibility |
| display metadata for Temporal-managed work | Temporal Memo + derived workflow metadata |
| artifact bytes | Artifact system |
| artifact metadata / linkage | Artifact metadata tables + workflow refs |
| user auth / ownership policy | MoonMind control plane |
| workflow product payloads | MoonMind adapters over canonical sources |

---

## 6. Source layering model

```mermaid
flowchart TD
    A[MoonMind API] --> B[Temporal workflow start/update/signal/cancel]
    B --> C[Temporal Workflow Execution + History]
    C --> D[Temporal Visibility\nSearch Attributes + Memo]
    C --> E[Artifact refs]
    D --> F[Projection sync / reconciliation]
    E --> F
    F --> G[TemporalExecutionRecord\napp-local projection]
    G --> H[Compatibility APIs / dashboard aggregators]
    D --> H
```

Interpretation:

- **Temporal Workflow + Visibility** is the canonical runtime layer.
- **Projection rows** are downstream read models.
- **Compatibility APIs** may consume projection rows, but must not invert the authority relationship.

---

## 7. Projection components

The repository contains a concrete projection-backed execution layer.

### 7.1 `TemporalExecutionRecord`

`TemporalExecutionRecord` is currently an app-local row keyed by `workflow_id` and includes:

- identity: `workflow_id`, `run_id`, `namespace`, `workflow_type`, `owner_id`, `owner_type`, `entry`
- lifecycle: `state`, `close_status`, `paused`, `awaiting_external`
- list/detail metadata: `search_attributes`, `memo`
- refs: `artifact_refs`, `input_ref`, `plan_ref`, `manifest_ref`
- mutable execution context: `parameters`, `pending_parameters_patch`
- operational counters: `step_count`, `wait_cycle_count`, `rerun_count`
- idempotency/cache helpers: `create_idempotency_key`, `last_update_idempotency_key`, `last_update_response`
- projection sync metadata: `projection_version`, `last_synced_at`, `sync_state`, `sync_error`, `source_mode`
- timestamps: `started_at`, `updated_at`, `closed_at`

### 7.2 `TemporalExecutionService`

The service:

- creates execution rows
- lists and counts them with local pagination tokens
- issues Temporal update/signal/cancel RPCs and then updates/syncs the local projection rows to mirror Temporal state
- updates `search_attributes` and `memo`
- mutates `run_id` on Continue-As-New style rerun behavior
- returns execution counts from Postgres-backed projections with `countMode="exact"`

### Projection mutation ownership

`api_service.core.sync.mutate_execution_projection` is the shared mutation
boundary for Temporal reconciliation, service projection upserts, API
reschedule/plan-binding patches, worker-created input snapshot refs, and
Omnigent runtime-binding refs. Callers own transaction commit and retry. It
locks canonical then projection rows and preserves semantic `updated_at`;
`last_synced_at` measures synchronization, not lifecycle progress. A stale
same-run running snapshot cannot reopen a terminal row.

| Writer | Owned fields |
| --- | --- |
| Temporal reconciliation | Lifecycle identity, state, close evidence, semantic timestamps and workflow metadata |
| Execution service / API routes | API parameters and local idempotency/finish helpers, admitted `scheduled_for` hints, and plan-binding memo keys, reconciled with newer lifecycle evidence |
| Input snapshot persistence | Immutable task input snapshot memo fields and retained artifact refs |
| Omnigent binding persistence | Runtime binding ref, revision, fencing generation and binding state |

Field authority: a Temporal observation refreshes lifecycle but never changes
the authorized principal, execution identity, or immutable admission
parameters (stored values win; new parameter keys may be introduced). When
canonical and projection rows disagree, the canonical admission record wins
for protected identity/parameters even if the projection row carries a newer
timestamp — protected values are never copied from the divergent projection
row. A
canonical write supplies API fields but still may not move an existing
execution to a different owner/namespace/type or rewrite immutable creation
keys — those raise and must go through the existing API owner/coordination
path. Snapshot and binding owners patch only their memo keys and artifact
refs; snapshot identity is immutable and binding revisions cannot move
backwards. A rejected mutation fails the calling route, which never writes the
same fields directly instead, so a response cannot report lineage that was not
persisted. The one direct snapshot write is an edit or rerun of the same
workflow, which replaces or relabels that workflow's own snapshot. Repair-status bookkeeping (`sync_state`/`sync_error`/`source_mode`
only) and artifact-linkage rows are narrow bookkeeping writes that never touch
lifecycle, identity, parameters, or memo.

Read-boundary error semantics: the locked
reads require the supported `AsyncSession` contract (`SELECT ... FOR UPDATE`
via `session.get(..., with_for_update=True)`). Genuine absence returns `None`
and repairs the missing projection inside a savepoint; any other
database/adapter failure — including a miswired wrong-type row or a flush
failure — propagates to the caller. It never retries unlocked, creates a
missing row, or reports a fresh projection. The caller keeps bounded recovery
(commit/retry/rollback, per-item savepoints in batch sync) and reconciles
uncertain commits by execution/observation identity, never by restarting the
workflow. Concurrent absent-row creation converges on one row per workflow;
row locking, bounded conflict retry, and savepoint/rollback isolation are
proven on PostgreSQL, which SQLite suites cannot cover.

The execution service supplies complete parameter and ordinary memo snapshots,
so intentional deletion of recovery or waiting metadata is retained. Temporal
and owner-specific patches preserve fields they do not own. Missing Temporal
metadata cannot erase local fields. Artifact refs accumulate;
snapshot identities cannot be replaced; binding revisions cannot move backwards
or disagree on identity at the same revision. The mutation boundary repairs a
missing projection from the canonical source and reconciles divergent rows.
Reconciliation/backfill remains required because Temporal and Postgres do not
share a transaction.

The canonical workflow registry explicitly assigns `product`, `operator`, or
`excluded` projection scope. `MoonMind.UserWorkflow` belongs in product
execution views. Retired product types listed in
`HISTORICAL_PRODUCT_WORKFLOW_TYPES` (currently `MoonMind.ManifestIngest`)
have `historical` scope: they are
never registered or launchable, but their old-release rows stay readable
through detail, projection sync, and artifact readers.
`require_product_projection` admits only
registered product types unless a reader passes `include_historical=True`.
The executions router's owned-execution loader denies historical rows by
default and only read routes opt in, so every mutating route (signal, cancel,
update, reschedule, rerun, continue, recovery, publication retry, checkpoint
branches) answers a permanent `409 execution_historical` before any Temporal
call or durable write. The service control helpers raise
`TemporalExecutionHistoricalTypeError` for non-HTTP callers. Detail offers no
actions for a historical row, and missing owner evidence is reported as an
empty `ownerId`, never as `system`.
Internal supervisors, managers and control
owners have operator scope; janitors and reconciliation loops are excluded.
Unknown types are reported as unknown and never relabeled as UserWorkflow.
Product admission and list/detail readers enforce the same registry policy.
The execution list, metrics, and facet paths share one query
builder (`_build_temporal_execution_query`) whose product-domain clause is
derived from the registry (`_product_temporal_scope_query`), with the
caller's owner filter applied in the same upstream query and stays limited
to `product_workflow_types()`. `GET /api/executions` has only this
implementation: an omitted `source` equals `source=temporal`, and the list
never describes or writes rows; detail reads repair projections.

Direct-Temporal list totals are always `estimated_or_unknown` with a null
count: the page is filtered per row through
the registry policy, so an upstream visibility count is not the product total
— an excluded type may sit entirely on a later page. An excluded-only page
legitimately returns zero items with the underlying continuation token
preserved; callers must keep the Next control enabled and must not treat that
page as an empty repository or end of results. Single-page fetch only — no
overscan drain of the upstream list.

Authorization precedes disclosure on direct-ID paths: exclusion reason codes
(`workflow_type_operator_only`, etc.) are returned only to callers already
authorized to see diagnostics (admins); every other caller receives the same
generic `execution_not_found` shape as a failed ownership check, with no raw
provider state. Product visibility never implies control capability: Pause,
rerun, edit, and continuation support are governed by the existing
action-capability owners (remediation capability matrix, per-workflow Update
validators, system quiesce enumeration in `WorkerPauseSystem.md`), not by
projection scope.

Operator children (`MoonMind.AgentRun`, sessions, container jobs,
merge/publication recovery, and the rest of the operator catalog in
`WorkflowTypeCatalogGenerated.md`) stay out of ordinary product task cards and
remain reachable only through their existing authorized diagnostics/detail
surfaces and parent links; registry scope alone grants no route. The
per-child mapping is:

| Operator child | Authorized detail route / read model | Parent link from product execution |
| --- | --- | --- |
| `MoonMind.AgentRun` | `GET /api/agent-runs/{id}/observability-summary`, `/api/agent-runs/{id}/observability/events`, `/api/agent-runs/{id}/diagnostics`, `/api/agent-runs/{agent_run_id}/artifact-sessions/{session_id}` (`api_service/api/routers/agent_runs.py`); owner-checked via `_require_observability_access` / `_require_agent_run_access` against the execution owner binding, with parent-workflow fallback | Execution detail `agentRunId` (memo / search attributes / parameters, surfaced as `agentRunId`) |
| Agent / omnigent sessions | `GET /api/agent-runs/{agent_run_id}/artifact-sessions/{session_id}` and `/api/sessions/{session_id}/resources` (`api_service/api/routers/agent_runs.py`); authorized through the parent agent run with `_require_agent_run_access` | Session snapshot embedded in the agent-run observability summary (`sessionId`, `sessionSnapshot`) |
| Container jobs (`MoonMindContainerJobWorkflow`) | `/api/v1/container-jobs/{job_id}` (+ `/logs`, `/artifacts`, `/cancel`) (`api_service/api/routers/container_jobs.py`); owner-scoped `ContainerJobService` preserving durable owner keys after operator admission or scoped machine verification | No product parent link; jobs are addressed directly by `job_id` under the caller's own ownership scope |
| Merge automation (`MoonMind.MergeAutomation`) | No standalone product route; read model is the parent execution detail `mergeAutomation` summary (`_enrich_execution_merge_automation`) with the child `workflowId` link and resolver children (`resolverChildren[].detailHref`) | `mergeAutomation.workflowId` + `resolverChildren[].workflowId` on the owning product execution |
| Publication recovery (`MoonMind.PublicationRecoveryV1`) | No standalone product route; read model is the parent execution detail `actionEvidence.publicationRecovery*` fields (`publicationRecoveryWorkflowId`, phase/result) | `actionEvidence.publicationRecoveryWorkflowId` on the owning product execution |

Cross-owner and operator/excluded access on every path above fails closed
with the generic `execution_not_found` / `403` shapes (no internal type or
child data disclosed); product detail links for the owning user keep working
after exclusions are introduced (covered by
`tests/unit/api/routers/test_executions.py`: `test_owner_product_detail_surfaces_operator_child_parent_links`
and `test_operator_type_detail_stays_out_of_product_cards_for_non_admin`). Previously
misclassified rows are repaired only through the shared projection-mutation
owner (`mutate_execution_projection`, §7.2 field ownership) against
authoritative workflow/run and owner evidence: correct projection metadata
without restarting work, changing terminal outcomes, transferring ownership,
or deleting artifacts. Unknown or unreachable executions stay
reconciliation-needed — never deleted or relabeled by guess. Continue-As-New
and current-versus-historical run selection remain the shared mutator's
responsibility.

### 7.3 `ExecutionModel`

The `/api/executions` response model exposes:

- `workflowId`
- `runId`
- `workflowType`
- `state`
- `temporalStatus`
- `closeStatus`
- `searchAttributes`
- `memo`
- `artifactRefs`
- timestamps

The lifecycle truth behind these fields comes from Temporal, not from a local state machine.

---

## 8. Source-of-truth matrix

### 8.1 Steady-state matrix for Temporal-managed executions

| Data / behavior | Source of truth | Projection role | Notes |
| --- | --- | --- | --- |
| `workflow_id` | Temporal start result | cached copy | stable identity; never generated independently once Temporal start is authoritative |
| latest `run_id` | Temporal | cached copy | updated in place on Continue-As-New |
| `workflow_type` | Temporal start input / execution type | cached copy | should never diverge after creation |
| Temporal-backed `taskId` compatibility handle | MoonMind adapter over canonical `workflowId` | derived alias only | for Temporal-backed compatibility surfaces, `taskId` must equal `workflowId`; projection must not mint a second durable ID |
| domain `state` (`mm_state`) | workflow-driven Search Attribute + lifecycle mapping | cached copy for joins and compatibility reads | Temporal close status and `mm_state` must stay consistent |
| close / terminal status | Temporal | cached copy | `completed|failed|canceled|terminated|timed_out` mapping remains canonical in Temporal |
| list filters / ordering | Temporal Visibility | optional cache/fallback | final Temporal list behavior must follow Visibility semantics |
| `memo.title` / `memo.summary` | workflow / Temporal Memo | cached copy | projection may denormalize for compatibility APIs |
| `artifact_refs` | workflow + artifact linkage | cached copy | large blobs remain outside workflow history |
| input/plan/manifest refs | workflow inputs + artifact system | cached copy | safe to mirror for compatibility/detail pages |
| planned step structure | plan artifact | optional derived cache | authoritative planned list comes from the plan artifact once planning completes |
| live step ledger | workflow state + workflow query | optional derived cache | authoritative for current/latest run step status, attempts, checks, and refs |
| step-scoped evidence refs | artifact linkage + managed-run observability | optional derived cache | projection may group by step, but must not invent “latest” semantics locally |
| ownership filter (`mm_owner_type` + `mm_owner_id`) | MoonMind auth policy mirrored into Temporal | cached copy | MoonMind owns auth; Temporal stores the searchable mirror; projection rows now mirror explicit owner type and owner id values |
| create/update idempotency behavior | MoonMind API contract | local helper state allowed | dedupe is an API concern, not a Temporal history replacement |
| page tokens / count semantics for Temporal list APIs | Temporal Visibility read path | local fallback only | avoid baking DB-offset assumptions into final Temporal-backed APIs |

---

## 9. Projection model

### 9.1 Core rule

There is **one primary execution projection row per Workflow ID**, not per run.

That means:

- `workflow_id` is the stable primary key
- `run_id` is the **latest known run** for that workflow chain
- Continue-As-New updates the existing row instead of creating a second primary execution row

### 9.2 What the primary projection row is for

The primary projection row exists to support:

- compatibility APIs that are not yet direct Temporal consumers
- workflow console views that still need MoonMind-shaped joins
- local indexing and exact counts where explicitly allowed
- repair and observability tooling
- optional degraded-mode reads when the authoritative source is temporarily impaired

### 9.3 What the primary projection row is not for

The primary projection row must **not** become:

- a second lifecycle engine
- a substitute for workflow history
- the audit source for per-run replay or debugging
- a place to reintroduce legacy queue semantics for Temporal task queues
- the authoritative store for step truth

### 9.3A Derived step projection

A separate derived read model such as `execution_step_projection` is allowed for:

- fast dashboard step reads
- degraded mode
- compatibility joins
- future run-history and step-execution views

Rules:

- it is keyed by `(workflowId, runId, logicalStepId, attempt)`
- it reconciles from workflow step state, plan artifacts, artifact linkage, and managed-run refs
- it must not become the authority for step ordering, status, or attempts

### 9.4 Projection sync metadata

The schema includes explicit sync metadata:

- `projection_version`
- `last_synced_at`
- `sync_state` (`fresh | stale | repair_pending | orphaned`)
- `sync_error`
- `source_mode` (`projection_only | mixed | temporal_authoritative`)

That metadata is still a projection concern, not a claim that the projection has become authoritative.

Freshness is truthful: duplicate observations preserve freshness without
producing another meaningful revision; stale observations contribute no new
refs; partially decoded observations yield `REPAIR_PENDING`, not `FRESH`; and
the inline current-summary artifact ref list is bounded (overflow stays behind
artifact linkage/history, never as unbounded summary growth).

---

## 10. Write-path contract

### 10.1 Start execution

Behavior for a Temporal-managed start:

1. MoonMind API authenticates and validates the request.
2. MoonMind starts the Temporal workflow.
3. Temporal returns canonical execution identity.
4. MoonMind writes or upserts the projection row from the canonical start result.
5. MoonMind returns the execution payload.

Rules:

- The system should not mint an authoritative local execution before Temporal accepts the start.
- If Temporal start fails, no production projection row should survive as an active execution.
- If Temporal start succeeds but projection upsert fails, the workflow still exists. MoonMind should treat projection repair as follow-up work, not rewrite history to pretend the start never happened.

### 10.2 Update execution

Behavior:

1. Validate caller authorization and request shape.
2. Send the Update to Temporal.
3. Use the workflow response as the authoritative accept/reject result.
4. Refresh or repair the projection from Temporal-visible state.

Rules:

- Do not accept an update purely by mutating the projection if the underlying workflow rejected it.
- Local cached update responses may exist for idempotency, but the authoritative update effect comes from Temporal/workflow logic.

### 10.3 Signal execution

Behavior:

1. Validate caller / webhook policy.
2. Send Signal to Temporal.
3. Refresh projection from Temporal-visible state.

Rules:

- Projection should reflect that a signal was processed, but the signal must not be modeled as a projection-only state transition once the workflow is live.
- Webhook or external callback authenticity remains a MoonMind policy concern even when the transport is a Temporal Signal.

### 10.4 Cancel execution

Behavior:

1. Authorize cancel request.
2. Send cancel/terminate request to Temporal.
3. Let Temporal terminal status become authoritative.
4. Refresh projection from the resulting close state.

---

## 11. Read-path contract

### 11.1 Read posture for Temporal-managed executions

For Temporal-managed work:

- **list/filter/count** should come from Temporal Visibility
- **detail/describe** should come from Temporal execution state plus safe MoonMind enrichment
- **workflow product views** may merge projection data or other local joins, but must preserve canonical Temporal identifiers internally

### 11.2 Projection-backed reads are allowed only for explicit reasons

Projection-backed reads are still allowed when one of these is true:

- the route is explicitly in prototype mode
- the route is a compatibility adapter not yet moved to direct Temporal reads
- the route needs local joins not present in Temporal Visibility
- the system is in a degraded mode where projection fallback is allowed

### 11.3 Sorting and count semantics

Rules:

- For Temporal-managed list APIs, sort semantics should align with `mm_updated_at` and other approved Visibility fields.
- `countMode` must reflect the actual source behavior.
- Exact counts are allowed when the active source can provide them truthfully.
- `estimated_or_unknown` is an acceptable truthful mode once a route is genuinely Temporal-backed and exact count is unavailable or operationally misleading.
- Once a route becomes truly Temporal-backed, avoid pretending that a projection-only exact count is the canonical answer for a Temporal query.

### 11.4 Compatibility surfaces

Product surfaces such as `/workflows/*` may present a unified workflow view across multiple backends.

Rules:

- They may use projections and joins.
- They must not erase the fact that a given row is backed by Temporal.
- They must not invent queue-order semantics for Temporal task queues.
- They must preserve `workflowId` and source metadata internally even if the UI still leads with `taskId`.
- For Temporal-backed rows, compatibility surfaces must preserve the fixed identifier bridge: `taskId == workflowId`.

---

## 12. Reconciliation and repair model

### 12.1 Required repair triggers

Projection repair should happen through more than one path:

1. **post-mutation refresh** after start/update/signal/cancel where practical
2. **periodic sweeper** that compares recent Temporal executions against projection rows
3. **repair-on-read** when a requested row is missing or obviously stale
4. **startup/backfill repair** after outages or deployments

### 12.2 Drift types and repair rules

| Drift type | Repair rule |
| --- | --- |
| projection row missing, Temporal execution exists | create/upsert projection from Temporal truth |
| projection row exists, latest `run_id` stale after Continue-As-New | update row in place with latest `run_id`; preserve `workflow_id` |
| projection `state` or `close_status` disagrees with Temporal | trust Temporal and overwrite projection |
| projection `search_attributes` or `memo` stale | refresh from current Temporal-visible values |
| projection row exists but Temporal execution does not | mark row `orphaned` / quarantine; do not present as active execution by default |
| artifact refs diverge | refresh from canonical workflow/artifact linkage and deduplicate |

### 12.3 Repair ordering

When repairing a row, prefer this order:

1. execution existence and identity
2. current run and terminal status
3. domain state / search attributes
4. memo display fields
5. artifact refs and convenience fields
6. local sync metadata

### 12.4 Consistency expectation

MoonMind should treat the projection layer as **eventually consistent** with Temporal since the flow is Temporal-backed.

Desired posture:

- synchronous best-effort refresh after user mutations
- asynchronous repair for missed or failed syncs
- staleness measured in **seconds-level operational windows**, not long-lived manual repair by default

This is a posture statement, not a locked numerical SLO yet.

---

## 13. Degraded-mode rules

### 13.1 Temporal unavailable for writes

If Temporal is unavailable for workflow start/update/signal/cancel:

- reject the mutating operation
- do not create a production ghost row that pretends the execution exists
- allow projection-only fallback only in explicitly isolated local-dev/test modes

### 13.2 Temporal Visibility degraded, execution truth still reachable

If Visibility is degraded but workflow truth is otherwise reachable:

- detail endpoints may still serve direct execution data where possible
- list endpoints may temporarily fall back to projection data **only if** the route explicitly allows stale-read fallback
- stale fallback should be observable in logs/metrics and ideally marked internally
- stale fallback must not quietly preserve a canonical-feeling exact count or freshness claim if the route can no longer support it truthfully

### 13.3 App DB / projection store unavailable

If the projection store is unavailable but Temporal is healthy:

- canonical execution truth still exists in Temporal
- direct Temporal-backed reads/writes may continue where the route supports them
- compatibility surfaces depending on projections may degrade or return partial results
- projection repair must backfill missed rows once the DB recovers

---

## 14. Continue-As-New and run history

### 14.1 Primary rule

The primary execution projection is keyed by **Workflow ID**, not Run ID.

### 14.2 What changes on Continue-As-New

On Continue-As-New:

- `workflow_id` stays the same
- `run_id` changes to the latest run
- `state`, `summary`, counters, and other mirrored fields update to the latest canonical values
- the primary projection row is updated in place
- `started_at` remains the logical execution start rather than becoming a per-run start timestamp

### 14.3 What we do not duplicate by default

By default, MoonMind should not create a second primary execution row for every run in a Workflow ID chain.

If the product later needs a per-run audit or run-history view, add a **separate run-history projection** instead of overloading the primary execution row.

### 14.4 `rerun_count`

`rerun_count` is a local convenience field and may remain useful for compatibility/UI messaging, but it must not become the only audit source for run history.

Temporal remains the authoritative source for the run chain.

### 14.5 Run-chain successor evidence and logical completion

Ordering selects the freshest stored row by semantic timestamps, and the
no-reopen check applies within the same run. A different run without a
reliable timestamp needs positive run-chain evidence (`previous_run_id` /
`first_run_id` linkage); arrival time is not proof that it is the successor.
Equal semantic timestamps across runs, missing timestamps without linkage, and
late-predecessor observations stay stale and yield
reconciliation-needed status rather than replacement, restart, or
predecessor-close-as-success.

`CONTINUED_AS_NEW` closes one run but continues the logical workflow: it is
never terminal logical completion at the individual-run level, so the
projection stays non-terminal and the successor run can advance the one
logical-workflow projection.

---

## 15. Ownership and responsibilities

### 15.1 Workflow authors

Workflow authors own:

- lifecycle transitions emitted through Temporal
- correct Search Attribute and Memo updates
- invariant-preserving Update/Signal behavior

### 15.2 API / control plane owners

API owners own:

- auth and ownership enforcement
- idempotency policy at the API boundary
- compatibility route behavior
- projection schema and repair orchestration

### 15.3 Projection / data-plane owners

Projection owners own:

- sync jobs / repair jobs
- orphan detection
- consistency metrics and alerts
- schema evolution for compatibility and local read models

### 15.4 UI / dashboard owners

UI owners may consume projection-backed views, but must not define lifecycle truth independently of the canonical execution layer.

---

## 16. Acceptance criteria for this document

This document is complete enough to guide implementation when all of the following are true:

1. The source-of-truth matrix is accepted.
2. Projection rows are explicitly defined as downstream read models for Temporal-managed work.
3. The Temporal-backed identifier bridge is fixed: `taskId == workflowId` for compatibility surfaces.
4. Write-path rules are fixed for start/update/signal/cancel.
5. Read-path rules are fixed for Temporal-backed list/detail and compatibility surfaces.
6. Reconciliation rules are defined for missing, stale, and orphaned rows.
7. Continue-As-New handling is unambiguous for the primary execution projection.
8. Degraded-mode behavior forbids ghost rows in production.

---

## 17. Open questions to lock next

1. Do we want a dedicated per-run projection table for future run-history UI, or keep run history fully Temporal-native until demanded?
2. Which sync mechanism becomes primary: post-write refresh only, periodic sweeper, workflow-emitted events, or a hybrid?
3. Do compatibility surfaces need a formal freshness marker once projection fallback is allowed for degraded-mode reads?

---

## 18. Summary

MoonMind is moving to a model where **Temporal owns execution truth** and **Postgres projections mirror it for compatibility and local read needs**.

The architectural rule to preserve is:

> For Temporal-managed executions, Projection is a read model, not a second workflow engine.

That rule allows MoonMind to:

- keep unified workflow product surfaces over mixed backends
- support local joins, counts, and fallback reads where needed
- avoid long-term dual-write ambiguity
- adopt Temporal-native lifecycle, visibility, and Continue-As-New semantics without hiding them under a conflicting local state machine
