# Codex via Omnigent Support and Cutover

This document owns Codex support evidence and the direct-Codex compatibility
and retirement record; selection and rollout controls are owned by
[Runtime-Provider Rollout Policy](./RuntimeProviderRollout.md).
“Supported” means repository evidence or a protected live artifact
independently proves the row. Code presence alone is “implemented” or
“unverified,” never “supported.” The Codex harness is a first-class choice in
the normal Create catalog; readiness may steer an operator to connect OAuth or
repair a live dependency. Missing optional release evidence does not hide or
disable ordinary admission: ordinary admission can truthfully record an
uncertified tier, while explicit strict certification still requires its actual
evidence. The end-to-end product-path sequence, field authority, and failure
matrix this support state qualifies are reconciled in
[Normal Codex product-path reconciliation](./NormalCodexProductPathReconciliation.md).

> Ordinary new work (Workflow Create, schedule create) resolves through the
> shared runtime-target selection boundary
> (`moonmind.workflows.executions.new_work_runtime`). Besides the rollout
> policy, whose deployment-owned rollback list
> `MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK` stops new Omnigent work, future
> admission answers only to the bounded direct-retirement cutoff
> `MOONMIND_CODEX_DIRECT_RETIRED_AT` (`moonmind.omnigent.codex_cutover_drain`).
> The retired Codex phase settings are no longer read.

## Compatibility inventory

| Direct Codex surface | Classification | Owner and supported behavior | Evidence contract / control | Removal condition | Rollback implication |
| --- | --- | --- | --- | --- | --- |
| Persisted sessions, provenance, event journal, artifacts and checkpoints | required historical-read compatibility | API read model and Workflow Detail render truthful `codex_direct_compat` and legacy evidence without a live worker | `tests/unit/omnigent/test_direct_compat_historical_reads.py` (pure journal read via `OmnigentBridgeSessionStore.list_event_page`) plus configured retention inventory; always readable | retention has elapsed and lossless migration or approved archival is proven | never rewrite provider, host, or runner identity |
| Recorded and in-flight workflow/activity payloads | required in-flight Temporal-history compatibility | Temporal workers retain decoders, activity bindings, and patch behavior needed by supported histories | `tests/unit/workflows/temporal/test_run_replayer.py::test_github_3518_cutover_runtime_parameter_histories_replay` replays start payloads with and without a recorded `runtimeCutover` block on one current worker; `::test_github_3518_pre_cutover_runtime_history_replays_on_current_worker` replays a pre-cutover history driven by a real activity | no open history can schedule/retry the binding and retention policy permits removal | roll back only to a worker version that replays the same histories |
| `moonmind.codex_direct_compat.v1` event producer | temporary bridge-event compatibility producer | direct managed-session adapter emits normalized events with direct provenance; it is not Omnigent | explicit `parameters.communication.mode=omnigent_bridge`; parity and deduplication tests | shared-realizer Codex coverage, projection parity, historical retention, and no schedulable compatibility activity | retain while rollback can restore direct launch |
| Explicit direct Codex selection | explicit compatibility choice during a bounded migration window | shared selection and admission owners preserve explicit intent; no implicit fallback from explicit Omnigent | current rollout controls, direct-retirement cutoff, and code-owned admission class | affected new admission is closed and its actual retained consumers are handled | only those controls can restore a supported choice |
| Direct/Omnigent comparison fixtures | test fixture/comparison substrate | conformance owners retain bounded fixtures and `dual_write` comparison diagnostics | hermetic conformance and replay suites | may be archived after direct retirement; keep minimal historical decoder fixtures | no production scheduling authority |
| Direct launch worker, launch-only UI, readiness/config flags and duplicate capacity paths | obsolete launch/configuration path eligible for removal | runtime owners stop affected new admission; Provider Profile ledger remains the mutable credential-capacity owner | current admission controls and owner-specific active-work, history, and cleanup checks | no supported new work can schedule the removed path; required histories, reads, and recovery remain safe | retain an executable path only for an actual consumer or authorized rollback |

## Direct-Codex retirement and drain

The single deployment-owned retirement cutoff `MOONMIND_CODEX_DIRECT_RETIRED_AT`
closes the direct lane to new work once its instant passes; unset preserves the
usable path until its qualified replacement is available. Rollback affects
future admission only and never mutates immutable per-run runtime/profile/policy
snapshots. A denied or failed explicit Omnigent selection is an error; it never
invokes direct Codex.

`moonmind.omnigent.codex_cutover_drain` also owns the drain report:
clean/active/unknown/blocked per item (a raising source is `unknown`) and the
retained-history disposition per branch with its consumer and removal condition;
it never terminates workflows, erases evidence, or deletes credential volumes.
`moonmind drain-inventory` runs it once over PostgreSQL (one read-only
transaction) and Temporal visibility for recorded `codex-profile-bound@1` plans,
queued starts and retries, recorded `omnigent-opencode@1` plans and explicit
Host Class requests, open workflows on the legacy `TEMPORAL_WORKFLOW_TASK_QUEUE`,
and open `MoonMind.ControlStopContinuation` executions, and exits 1 unless every
item is clean. An enabled schedule keeps its recorded plan active, because each
refresh and occurrence loads that plan. A read that waits past its statement
timeout, for example behind a migration lock, reports its categories as
`unknown`. Open `MoonMind.AgentSession` children are listed for information
only, since that path is still supported.

Workflow start parameters keep the serialized `runtimeCutover` key as passive
new-work target/policy provenance from `new_work_evidence`, without a phase
gate. Older records with `policyVersion: moonmind.codex-omnigent-cutover/v1` and
their phase fields keep their historical meaning; they are never rewritten and
select nothing.

## Create catalog readiness

`GET /api/omnigent/codex-catalog-readiness` reports operational launch blockers
as `gateReasons`. Runtime registration, schema, WebSocket, worker/backend,
janitor, profile, and policy checks gate admission; the readiness subset that
gates is `REQUIRED_FOR_ADMISSION` in
`moonmind/omnigent/control_plane/readiness.py`. `admissionReadiness.capabilities`
also reports signals that never gate admission: `server_build`, `ui_build`, and
`host_build` are ready when a runtime-owned build attestation younger than 24
hours exists (`ui_build` also needs its UI build ref), `exact_image` when that
attestation's images match a valid launch policy, and `protected_live_evidence`
carries the age of authenticated acceptance-canary bootstrap evidence, otherwise
unknown. No capability compares source revisions, and a first ordinary launch
needs neither prior session observations nor protected evidence. The workflow
supervisor reports readiness and registration for its child workers; worker
build identities are recorded independently and do not have to match for new
admission. Create polls this projection every two seconds while it shows a
recoverable reason, which is when the stack is least healthy, so its reads of the
append-only Omnigent ledgers use live leases and index seeks and cost the same
however much history has accumulated.

The canonical Compose path enables the bridge and internal endpoint by default,
seeds an active portable `codex` agent profile, resolves stock image tags to
immutable policy digests, and uses the on-demand policy. The API synchronizes
the stable upstream agent identity before activating that profile, keeps its
projection fresh, and retries transient image, bridge, or inventory startup
failures with capped backoff; no service restart is required for recovery.

## Capability support status

Statuses qualify claims, not admission, and do not ask anyone to restore removed
runtime capabilities.

| Capability | Mode(s) | Status | Independently resolvable evidence / gate |
| --- | --- | --- | --- |
| OAuth Provider Profile readiness and shared capacity | static, on-demand | implemented; live support pending | [`CodexCreateToHostContract.md`](./CodexCreateToHostContract.md), `tests/unit/omnigent/test_oauth_profile_lifecycle.py`; protected live matrix required |
| Stock proxy bridge | stock server/host | implemented; live support pending | [`ConformanceAndLiveSmoke.md`](./ConformanceAndLiveSmoke.md), `tests/integration/omnigent/test_bridge_proxy_fake_server.py`; immutable-image live artifact required |
| Retained embedded history | durable metadata, journals and captured artifacts | read-only; executable transport removed | [`EmbeddedHostAuthCompatibility.md`](./EmbeddedHostAuthCompatibility.md), `tests/unit/api/routers/test_omnigent_bridge_embedded_retirement.py` and `test_omnigent_workflow_chat.py` |
| Static and on-demand Codex host | Compose, Docker backend | implemented; live support pending | [`CombinedStackValidationAndRollback.md`](./CombinedStackValidationAndRollback.md), `tests/provider/omnigent/test_omnigent_smoke.py` |
| Create/edit/rerun/schedule/preset | authored external/omnigent request | Create implemented; strict full matrix pending | [`CodexCreateToHostContract.md`](./CodexCreateToHostContract.md), `tests/unit/services/test_omnigent_execution_plan_service.py`; protected end-to-end artifact required for the strict claim |
| Repository read, mutation, publication | workspace locator and mounted tools | implemented; live support pending | [`OmnigentHostMountedTools.md`](./OmnigentHostMountedTools.md), conformance case evidence required |
| Workflow Detail live/replay/resources/controls | proxy and direct compatibility events | supported hermetically; live Omnigent pending | `tests/integration/omnigent/test_bridge_conformance.py`, `tests/integration/omnigent/test_execute_fake_server.py` |
| Cancellation, timeout, failure, cleanup, janitor | static/on-demand | implemented; live support pending | `tests/integration/omnigent/test_execute_fake_server.py`, `tests/unit/omnigent/test_oauth_host_janitor.py`; live lifecycle artifact required |
| Checkpoint capture, reattach, cold restore, branches | external-state plus workspace evidence | partially implemented; unsupported as a complete matrix | [`CheckpointBranchSystem.md`](../Workflows/CheckpointBranchSystem.md); capture/restore/branch live evidence required |
| Operator/autonomous remediation | policy-bound actions | ordinary capability checks; live qualification unverified; autonomous gate closed | Existing action/admission/verification owners in [`WorkflowRemediation.md`](../Workflows/WorkflowRemediation.md) and [`RemediationVerificationCadence.md`](../Workflows/RemediationVerificationCadence.md); `TemporalExecutionService` rejects `admin_auto` |
| Initial/follow-up RAG | none; native retrieval is not provided | retired; explicit `rag`/`followUpRetrieval` requests are rejected before launch | `tests/unit/workflows/executions/test_execution_contract_retired_vector.py` |
| Persistent policy and agent-profile UI | immutable selected versions | partial; unsupported as a complete matrix | persisted policy/profile UI and snapshot evidence required |
| Enforced egress | host/runtime boundary | partial; unsupported | enforcement and denial evidence required; declarations alone do not qualify |
| Architecture and images | `linux/amd64`; digest-pinned server/host | amd64 evidence contract implemented; other architectures unsupported until proven | `moonmind/omnigent/conformance.py`; each supported architecture requires immutable-image live evidence |
| Direct runtime reads and compatibility selection | historical read; explicit choices under current admission controls | compatibility retained for actual consumers | [`OmnigentBridge.md`](./OmnigentBridge.md), `tests/unit/omnigent/test_direct_compat_historical_reads.py`, `tests/unit/workflows/temporal/test_run_replayer.py` cutover replay tests, compatibility inventory above |

## Remediation authority

Ordinary recovery uses the existing admission, target authorization, action
capability, approval, mutation guard, and exact-result verification owners.
Current-candidate PR checks reuse their source/action/verification/preservation
fixtures and the served remediation journey; low-level denial cases do not
require another browser-to-publication lifecycle or every fault/harness/host
combination. No live support is inferred from hermetic tests.

**Autonomous remediation stays disabled.** `TemporalExecutionService` rejects
`workflow.remediation.authorityMode` `admin_auto` through its own closed gate,
and normal Create authors only `observe_only` remediation. No evidence
document, catalog field, or live report grants that authority; enabling it
takes a deliberate change to that service owner.

## Upstream images

Upstream Omnigent server and host images used as release evidence are pinned by
SHA-256 digest and validated against the conformance profile. Apache-2.0 license
and notice ownership remains as recorded in `README.md`, `LICENSE`, `NOTICE`, and
the initialized `omnigent` submodule. Adding an architecture, image, protocol,
or upstream version requires a new conformance artifact before the status table
can mark it supported. This document says nothing about Claude Code support.
