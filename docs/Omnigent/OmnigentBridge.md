# Omnigent Bridge

Document Class: System / Feature Design View  
Owners: MoonMind Platform

## Related docs

- [`docs/Omnigent/README.md`](./README.md) — module entrypoint and contract owners
- [`docs/Omnigent/ContractOwnership.md`](./ContractOwnership.md) — per-file ownership map
- [`docs/UI/WorkflowChatPanel.md`](../UI/WorkflowChatPanel.md)
- [`docs/Omnigent/AgentProfiles.md`](./AgentProfiles.md)
- [`docs/Omnigent/CodexCreateToHostContract.md`](./CodexCreateToHostContract.md)
- [`docs/Omnigent/OmnigentAdapter.md`](./OmnigentAdapter.md)
- [`docs/Security/SecretsSystem.md`](../Security/SecretsSystem.md)
- [`docs/ManagedAgents/CodexCliManagedSessions.md`](../ManagedAgents/CodexCliManagedSessions.md)
- [`docs/Observability/LiveLogs.md`](../Observability/LiveLogs.md)
- [`docs/Temporal/ManagedAndExternalAgentExecutionModel.md`](../Temporal/ManagedAndExternalAgentExecutionModel.md)
- [`docs/Temporal/WorkflowArtifactSystemDesign.md`](../Temporal/WorkflowArtifactSystemDesign.md)
- [`docs/Temporal/VisibilityAndUiQueryModel.md`](../Temporal/VisibilityAndUiQueryModel.md)
- [`docs/ExternalAgents/AddingExternalProvider.md`](../ExternalAgents/AddingExternalProvider.md)

---

## 1. Purpose and authority

The **MoonMind Omnigent Bridge** is a MoonMind API capability that exposes Omnigent-shaped session, event, stream, resource, and control communication while MoonMind stays the durable orchestration, authorization, policy, and artifact authority.

```text
MoonMind Workflow / UI -> Omnigent Bridge -> stock Omnigent Server -> unchanged host / runner -> harness
```

MoonMind owns Temporal orchestration, Workflow/Step Execution/AgentRun identity, the durable Workflow-to-provider session binding, authorization of every request, capability and approval policy, outbound security scans, artifact refs, and audit evidence. The native Omnigent web application owns the Workflow Detail Chat interaction model; it is a presentation client behind the bridge, not a control plane or credential boundary. The host owns live execution, harness launch, runtime events, and resource reporting.

MoonMind treats the bundled Omnigent UI as trusted first-party code, so same-origin presentation is intentional; server-side binding authorization and untrusted-artifact protections still apply, and security changes are weighed equally with resilience and simplicity.

---

## 2. Design principles

- **Omnigent names at the boundary.** The bridge uses Omnigent's nouns and operations (sessions, events, streams, resources, snapshots, `interrupt`, `stop_session`) rather than a parallel MoonMind protocol.
- **MoonMind artifact authority.** Provider-native ids, URLs, host paths, and file ids may appear in redacted diagnostics or server-side mappings, never in place of MoonMind artifact refs in workflow evidence or `AgentRunResult.outputRefs`.
- **Unchanged host.** A stock Omnigent host works with no custom image or patch; deployment configuration supplies URLs, host auth, endpoint refs, and routing.
- **Native UI, central authority.** MoonMind serves the native application instead of reproducing it, but every native request crosses a binding-scoped boundary (§4.2). Client-side hiding is only an affordance.

## 3. Topologies

**Proxy mode** is the only selectable `hostProtocolMode` (`upstream_omnigent_server_proxy`), because stock Omnigent Server already owns the host/runner tunnel. The bridge persists bindings, idempotency state, and event and artifact refs, and calls stock session/event/resource/control APIs; the host speaks its native protocol, which the bridge treats as a versioned compatibility profile.

**Embedded mode** (`embedded_omnigent_compatible_server`) has been removed;
enabling it fails configuration validation. Its old URLs and tunnels answer
with `omnigent_embedded_transport_retired`, while retained metadata, journals
and transcripts stay readable through their existing owners; see
[`EmbeddedHostAuthCompatibility.md`](EmbeddedHostAuthCompatibility.md). The
Workflow Chat `embedded=1` presentation option is unrelated.

**Direct Codex compatibility** routes the bridge event model through the direct Codex managed-session adapter. It is a compatibility and historical-read path that emits bridge-shaped diagnostic evidence, not a second primary Chat renderer; see [`CodexSupportAndCutover.md`](./CodexSupportAndCutover.md).

---

## 4. Protocol surfaces

### 4.1 Provider/service session API facade

Every session-scoped operation on these Omnigent-shaped routes resolves and authorizes the durable binding before touching upstream state.

#### `omnigent.server.v1` compatibility matrix

| Operation | Facade route | Policy |
|---|---|---|
| Agents / hosts | `GET /api/agents`, `GET /api/hosts` | Bounded catalog and readiness; no credential or caller-selected host authority |
| Create/reuse | `POST /v1/sessions` | Workflow-owned idempotency, profile/policy resolution, first-message reconciliation |
| Snapshot / items | `GET /v1/sessions/{id}[/items]` | Bound sessions only; strict cursor pagination; identity virtualization |
| Attach | `POST /v1/sessions/{id}/attach` | Existing owned binding; conflicts fail closed |
| Message/interrupt/stop | `POST /v1/sessions/{id}/events` | Capability, expected state, audit, outbound scan |
| Delete | `DELETE /v1/sessions/{id}` | Cleanup capability; complete capture receipt (§12) |
| Stream | `GET /v1/sessions/{id}/stream` | Authorization on every connect and reconnect |
| Resolve elicitation | `POST /v1/sessions/{id}/elicitations/{eid}/resolve` | Approval authority, expected state, idempotency, audit |
| Files and diffs | `GET .../resources/environments/default/{changes,filesystem[/{path}],diff/{path}}`, `.../resources/files*` | Bounded, path-safe, traversal rejection, read capability |

### 4.2 Workflow-bound native Chat facade

The browser never names a provider session. It receives an opaque `chatBindingId` and uses `GET /omnigent-ui/workflow-chat/{chatBindingId}` and `/api/workflow-chat-bindings/{chatBindingId}/omnigent/{path}`. For every document, HTTP, SSE, WebSocket, resource, message, approval, terminal, and control request, including reconnects, the facade authenticates the caller, loads the binding, authorizes the operation against the Workflow Execution, verifies that any session reference maps to the bound session, rejects caller-supplied endpoint/session/host/runner/workspace/profile/credential identity, recomputes capabilities (§11), validates expected state, scans and audits mutations, strips MoonMind credentials, and forwards only to the server-resolved target.

The native HTTP surface admits only fields reviewed against the pinned server and runner entrypoints. Unknown fields, duplicate keys, and unreviewed media types are rejected before any mutation or upstream I/O; uploads contain exactly one `file` part; terminal creation cannot inject bootstrap flags, runtime specs, workspace roots, or sandbox overrides. A route without a verified upstream counterpart is not served. Session reads forward only the booleans `include_items`, `include_liveness`, `include_usage` and `refresh_state`, and ignore other names.

#### Versioned native-UI compatibility map

Route and transport coverage is one versioned map pinned to `omnigent.server.v1` (`moonmind/omnigent/native_ui_compat.py`). A route is either **served** (single-sourced from the facade allowlist, reviewed WebSockets included) or **compatibility_review_required** (authenticated and binding-validated, then failed closed with a compatibility diagnostic). An earlier HTTP bootstrap never authorizes a later WebSocket, and a terminal or revoked binding cannot open a new live transport. Terminal input/resize/close and browser-pane control require capabilities the facade does not grant; terminal viewing uses a separate read capability. Read-only terminal attachments are enforced in the MoonMind relay, which closes the attachment on any browser data frame; the upstream `read_only=true` flag is defense in depth.

#### Browser transport API preservation

An adapter that rebases native browser requests preserves the browser API the pinned application uses. An adapted `WebSocket` keeps constructor arguments, subprotocols, instance/prototype behavior, events, and static constants; an adapted `EventSource` keeps its options, behavior, and constants. Rebasing is idempotent and binding-scoped across fetch, XHR, SSE, and WebSocket.

#### Scoped bootstrap and compiled assets

The reviewed surface covers the compiled application's actual startup requests and response shapes, each with an explicit scoped operation or unsupported disposition in the compatibility map. Boot metadata and global-looking catalogs are reduced to binding-local projections so they never enumerate unrelated harnesses, sessions, or hosts, and a missing required transcript route is never disguised as an empty success. Assets, including JS-imported images, CSS URLs, and lazy chunks, resolve through the scoped asset surface; because a base tag does not scope references inside compiled JS or CSS, the bridge uses supported asset-base behavior or a bounded reviewed mapping rather than a root proxy or source rewriting.

#### Readiness and denial evidence

Readiness and failure behavior is described in [Workflow Chat Panel sections 4.1 and 11.1](../UI/WorkflowChatPanel.md#41-application-readiness-and-failure-containment). Serving authorization, compatibility, document delivery, rendered readiness, and transport health are separate facts, none of which grants later authority. Authorized bindings get stable reason codes distinguishing capability denial, stale authority, unsupported operations, and asset failure; unknown bindings get non-enumerating responses. The bridge never repairs a 403 by trusting browser flags or substituting a raw session id.

---

## 5. Components

The bridge consists of the session API facade (§4.1), the Workflow Chat binding and policy facade (§4.2, §15), the host protocol proxy (§3), the session store (§7), the event normalizer (§10), the resource harvester and artifact publisher (§12–13), and a read-only diagnostic Chat projection built from normalized events that falls back to legacy managed-run logs. §18 maps them to modules.

## 6. Configuration

The bridge reads a `moonmind.omnigent_bridge.v1` document from `OMNIGENT_BRIDGE_CONFIG_PATH` before registering routes; unset, it uses safe proxy-first defaults, and an unreadable or invalid document (including an unknown field) fails fast. `moonmind/omnigent/bridge_config.py` owns the schema: authority (Temporal and artifacts to MoonMind, live execution to the host), the `omnigent.server.v1` profile and proxy mode, public route mounts, capture defaults for its own harvests ([plans](./OmnigentAdapter.md#4-canonical-request-contract) govern launched runs), the first-message state machine, and journal and observability feeds. Per-request authorization, provider-session hiding, credential separation, capability intersection, and high-security scanning for native Chat are code-owned rather than configurable, so no configuration can disable them.

---

## 7. Durable data model

**`omnigent_bridge_sessions`** is keyed by `bridge_session_id` with unique `idempotency_key` and optional unique `chat_binding_id`. It records MoonMind and Omnigent identities, policy snapshot and evidence refs, first-message state, and coarse status (`declared`, `creating`, `active`, `completed`, `failed`, `canceled`, `timed_out`). `chat_binding_id` is an opaque lookup key, not a bearer capability. A turn's outcome ends only that turn; the row turns terminal through its owner's terminal record or a session-level outcome. Canonical session authority lives in `omnigent_sessions` and the control-plane repositories, while bridge rows keep attempt identity and evidence.

**`omnigent_bridge_session_events`** indexes redacted bodies by session and deduplication key. Before sealing, look up the body in `omnigent_journal_batches` in offset order. After sealing, `artifact_ref` identifies the normalized JSONL object. Lifecycle events have their own sequence numbers, so a row’s sequence need not match its line number. A successor Activity claims the journal before reading its committed prefix and tail, fencing writes and publication by its timed-out predecessor. Retrying a staged batch accepts only identical bytes; conflicting evidence is never overwritten.

**Mutation audit.** Every message, control, approval, terminal, or workspace mutation records the actor, operation, idempotency key, workflow/run/step and session ids, expected epoch/turn/elicitation, snapshot refs, normalized outcome, upstream correlation, and audit artifact ref. A provider event without this evidence can be displayed but never becomes authoritative approval or side-effect evidence.

---

## 8. Session creation

A create request carries the agent, `moonmind.*` correlation labels (workflow, AgentRun, Step Execution, idempotency key), host type, workspace, optional model and effort, and terminal launch args. The bridge validates principal and workflow authority, resolves immutable profile, policy, and launch snapshots, creates or reuses the row by idempotency key, resolves endpoint and agent server-side, forwards to Omnigent Server, persists provider session identity before the first message, allocates `chat_binding_id` only after the durable binding exists, and emits `session.created`.

For `host_type = managed`, caller-authored `host_id` and local absolute paths are rejected. For `host_type = external`, an authorized existing host binding and a valid external-host locator are required, and browser-authored absolute paths are still rejected on Chat routes.

---

## 9. Event posting contract

### 9.1 First message

The first `message` carries `moonmindFirstMessageDigest` and `moonmindIdempotencyKey` metadata and a `MoonMind-Omnigent-Run:` marker containing correlation id, key and digest. Its persisted states are `not_prepared -> prepared -> posting -> posted -> terminal`. `posted` confirms acceptance. Replay skips accepted messages. Ambiguous posting reconciles snapshots, pending inputs, item ids, events and the marker; unproven absence or a conflicting digest fails closed. When a delivered admission's runtime is cleaned without a terminal result, re-admission requests interrupted-step recovery. It leaves the journal bound to its original provider session and uses the existing recovery owner and budget.

Dispatch has a 150-second budget for runner-terminal setup, connect-time bootstrap and one recovery. `omnigent.submit_turn` allows 180 seconds per attempt and 600 overall; other events allow 60. The budget assumes the [OpenCode image](./OpenCodeHost.md)'s warm plugin cache, so a cold plugin download is an image defect.

### 9.2 Native follow-up messages

Every native composer message passes through the scoped facade, which validates authority and expected state, assigns or checks an idempotency key, and applies `MOONMIND_HIGH_SECURITY_MODE` to extracted text (messages, slash-command arguments, approval text, textual attachments). A blocked scan stops the upstream request and reports only redacted category and location. In high-security mode an unparsable schema, unavailable scanner, or uninspectable required payload fails closed; the bridge never forwards first and diagnoses later.

### 9.3 Marked-turn terminal authority

Native runners can acknowledge injection before beginning work. Generic terminal SSE frames are candidates; ordered snapshots and correlated native lifecycle evidence decide completion. Those snapshots skip usage, which Omnigent sums over every child session:

1. **Boundary and progress.** The marked user item or pre-dispatch item-id frontier scopes progress: subsequent `function_call`, `function_call_output`, or assistant `message` items.
2. **Completion.** A newly created, initially empty `codex-native` session can skip quiescence when uninterrupted post-dispatch running/idle edges, the visible marker, and a completed `phase=final_answer` all name the same response. Calls must be matched, with no pending input, approval, background work, interruption, child return, Plan mode, or newer user message. Any observed child signal permanently disables this shortcut, even if the child is later archived. One bounded child lookup must be empty; a fresh snapshot must still corroborate completion afterward. Otherwise the inactive transcript must remain unchanged for 60s after assistant text or 300s after tool output. Native `turn_diff` pairs are evidence-only; native `running` status remains authoritative. Neither a generic `response.completed` nor elapsed time overrides active work: `idle` beside an active response, approval prompt or queued input is stale and starts no wait, unless a terminal event already named that response. The step keeps reading the stream until that work clears or a bound below ends the turn. Stable matched tool-only output after a live completion event can instead request `OMNIGENT_SAME_SESSION_CONTINUATION_REQUIRED` after 300s; the continuation owner retains session, host, credentials and workspace during that continuation.
3. **Turn start.** One watchdog per attempt, anchored at acceptance (or reattach) and evaluated on every observation (snapshots, stream close, and a snapshot re-read at most every 30s on silence or on a heartbeat, terminal-repaint, or approval-request frame, since Omnigent sends heartbeats only on an idle stream and a TUI repainting behind a prompt keeps it busy), bounds the wait at 300s while nothing follows the boundary and no live response or prompt remains. A response id already named by a terminal event is stale and cannot defer it, and retries rebuild that set from the durable raw journal. Expiry fails with `OMNIGENT_CURRENT_TURN_NOT_STARTED` (`integration_error`, `retry_step_execution`), since no work exists to preserve. Normal cleanup releases host and credential authority, and the retry is a new Step Execution attempt with a fresh idempotency key.
4. **Host loss.** A Docker engine restart stops on-demand hosts without restarting them, and Omnigent then projects `runner_online`, `host_online`, and `host_resumable` as false while the turn stays frozen. After 180s of such observations with the turn unfinished, the attempt fails with `OMNIGENT_SESSION_HOST_LOST` and `retry_step_execution`. A successor is allowed only once the lost host is confirmed stopped; otherwise the attempt reports `successorBlocked` with `do_not_retry` and the lease stays fenced for the janitor. The successor runs on a fresh host under the same workflow and logical step, restoring the verified worktree archive when one exists or recording `restartLimitation: no_verified_workspace_checkpoint`, within the remaining execution ceiling; cancellation starts no successor. Any observation without a lost host restarts the grace.
5. **Unanswered approvals.** Workflow steps launch in a no-prompt permission mode, but a prompt can still appear and hold the turn open. Omnigent mirrors it in `pending_elicitations`, or, when only the terminal shows it, sets `blocked_on: "permission prompt"` on status edges; only newer servers repeat that in snapshots. A prompt that outlasts the step's progress-stall window, reattachment included, fails the attempt with `OMNIGENT_APPROVAL_UNANSWERED` and `do_not_retry`, and the redacted summary names it. Answering it, for example in Workflow Chat, restarts the clock. Other block reasons, queued `pending_inputs` and `waiting` (only background work left) ask nobody and keep their own budgets.
6. **Stalls.** An active or held turn whose ordered-work signature does not change cannot extend its execution budget through heartbeats and records `OMNIGENT_CURRENT_TURN_PROGRESS_STALLED`. The ambiguous-session cleanup fence holds and unresolved shapes report `OMNIGENT_CURRENT_TURN_TERMINAL_AMBIGUOUS`.
7. **Native rejection.** An explicit post-dispatch `session.status: failed` ends the turn when the marked message remains the latest user item and no response is active; the redacted error is preserved. A harness that never starts reports `response.failed` marked `undelivered`, leaving the message in `pending_inputs`; the attempt fails immediately with Omnigent's code (for example `agent_startup_pending`). Because `codex login status` only checks token presence, Codex exact-host attestation also inspects the mounted login read-only. A proven ended login fails with `OMNIGENT_HOST_HARNESS_NEEDS_AUTH` / `reauthenticate`, stopping automatic retries; it also records OAuth validation failure in Settings and refreshes provider routing, locked to the observed credential generation. Reconnected and operator-disabled profiles stay unchanged. Reconnect OAuth in Settings, then retry the failed step. Recording errors preserve the authentication failure and log safe diagnostics.

Heartbeats expose turn progress, durations, budgets, `turnUnsettledWork`, and `markedTurnObservationSource`, so operators can tell an injection echo, slow, held, and dropped turns apart. Event index fields replace NUL with U+FFFD for PostgreSQL, while the raw journal keeps the original and identities are hashed from it.

---

## 10. Stream and event normalization

The normalized journal records `postDispatchRawEventIndex` provenance for events after dispatch, committed before terminal reads, so on reattachment a journaled native failure is evaluated before reopening the stream and keeps its original code. Journals without this provenance use snapshot-based reconciliation.

Broken post-dispatch observation reads use marked-turn snapshot reconciliation and quiescence, never the native shortcut. Active turns retain their session and resources. The original read failure is logged, and harvested attempts retain `observationDiagnostics` even if reconciliation fails. Read-only GET responses can be reread within the existing bounded outage allowance. Delivered POST failures keep their uncertain-outcome handling and are never blindly replayed.

**Retention.** A bounded queue feeds the journal, which commits redacted raw and normalized JSONL to the database and indexes it before the turn acts on it. Journaling continues while the turn polls or storage is down, because Omnigent drops a reader with 1,024 waiting events. Up to 32 events share a batch. Activity retry replays published pairs and batches piecewise, including any unindexed tail. Batches seal into immutable artifact pairs at 256 events, about 4 MiB or turn end, moving locators in one transaction. Turn-end writes share the 75-minute outage window (§17).

Final capture redirects the index to complete journals. [Deployment transitions](../Steps/DockerComposeUpdateSystem.md#106-recreate-services) consolidate chunks and pending batches for older readers. Every journal copy keeps the run's `retentionDays`, at most seven. Recovery refs, pins and active claims protect evidence through cleanup.

**Shape and classes.** `moonmind/omnigent/bridge_events.py` owns the normalized `moonmind.omnigent_bridge.event.v1` shape (sequence, correlated ids, direction, type, normalized status, data, artifact refs, `metadata.moonmind` diagnostic visibility, `metadata.nativeFrame`, the bounded redacted frame Workflow Chat replays, and `metadata.elicitation`, an approval's id and verdict) and the recognized event classes. Unsupported types are captured in diagnostics; execution-critical drift fails closed and optional resource drift may degrade. Background-task, title, side-chat and task-journal notifications never set turn status: the status in a journal entry belongs to a step of Omnigent's own plan. They fail closed when malformed, and the journals keep bounded evidence without commands, notes or side-chat text, which only authorized live upstream readers see. Credential redaction targets path-shaped values, so event names such as `session.codex_approval_mode` survive it; that observation grants no authority.

---

## 11. Control and capability contract

| Intent | Control | Required authority |
|---|---|---|
| Send message | `type=message` | `sendMessage`, expected state, outbound scan, audit |
| Interrupt / stop | `type=interrupt`, `type=stop_session` | `interruptTurn` / `stopSession`, expected turn or session, audit |
| Resolve elicitation | native resolve route | Approval authority, expected elicitation, audit |
| Request harvest | bridge-local `harvest_session` | Artifact authority; no provider mutation |
| Clear/reset | native or new-session action | Explicit policy and session-boundary evidence |
| Terminal / workspace | native terminal and file routes | Separate create/input or read/write capability, path containment, audit |
| Model/effort/goal | native configuration route | Only when profile and launch policy permit per-session change |

Effective capabilities intersect upstream support, immutable launch policy, session state, and caller permission. Generic chat verifies the launch snapshot, current runtime, provider grant, credentials, canonical session and cleanup state, and host fences on lookup, after scanning, and after command claim. Parameter-only requests require a matching persisted plan and request-scoped runtime/host routing; projections without immutable launch evidence stay read-only. Stock snapshots lack capability maps: message support requires matching attested session, host, and harness. Explicit maps remain restrictive, and the native client receives the server’s filtered decision.

## 12. Resource harvesting and artifacts

The harvester copies changed, workspace and session files, diffs, and child sessions into `output.omnigent.*` and `runtime.omnigent.child_sessions*` artifacts. Limits: 30 seconds, 100 entries per listing, 10 MiB per listing or file, 256 MiB of contents. Decoded bytes count on arrival; listed sizes only rule downloads out. Once a session settles, a file whose size and time match in both listings is downloaded once for both. Indexes keep every page; anything left out is `degraded`, with reasons. Truncated previews count as unavailable; missing patches are optional. Children are named by their creation and update events, the parent's transcript and one listing read; each is saved once and stays recorded after it is archived. `childSessionsListed` tells a checked count of zero from an unknown one. Live browsing in Chat is non-authoritative.

Deleting the provider session afterwards is opt-in, separately for operator cancellation and the delete route. It removes the only other copy, so the bridge row needs a complete receipt: transcript, child sessions and enabled file listings were saved in full, the owning workflow can read them back, and the session has not continued since. Otherwise the provider copy stays, with the reason. A lost acknowledgement is settled by looking for the session; the janitor retries for a day. Revoked delivery never deletes.

## 13. Artifact outputs

Each terminal session produces the raw and normalized journals and initial and final snapshots unless capture settings omit them, and always `output.omnigent.capture_manifest.json` (recording those settings), `runtime.omnigent.diagnostics.json`, `checkpoint.omnigent.external_state.json`, and `runtime.omnigent.control_audit.jsonl`. Capture reads usage once for the final snapshot; `usage_included: false` there means unknown. Artifact references keep their content when later attempts reuse a filename. Generic-host runs also publish `generic-host-cleanup.json` with fenced cleanup results (skipped, never blocking cleanup, while artifact storage is unavailable) and, captured before the host container is removed, a redacted output tail (last 2000 lines, final 64 KiB) as `generic-host-logs.txt`, the only source for why a provider dropped or rejected a turn. Capture failures become `hostLogsCaptureError` and never block cleanup. If session drain fails, confirmed generation-fenced removal of the bound host can establish consumer shutdown; the failed drain stays in cleanup evidence. Unconfirmed removal keeps credentials and capacity held. Janitor recovery of a stale binding publishes no evidence. A failed cleanup logs its exception and sets the binding's `failureCode`. Each binding has its own janitor budget, and the next pass resumes where it stopped.

---

## 14. AgentRun integration

### 14.1 Request shape

An AgentRun uses `agentKind: external`, `agentId: omnigent`, with `parameters.omnigent` naming `endpointRef`, session host type and workspace, and capture flags. A direct managed runtime that emits bridge events declares that under `parameters.communication`; its approval and control events are rejected without full audit evidence. `communication.comparisonMode = dual_write` compares independently persisted event evidence for parity without creating a second primary timeline.

### 14.2 Terminal result

```json
{
  "outputRefs": ["art_final_snapshot", "art_normalized_stream", "art_capture_manifest"],
  "summary": "Implemented the change and opened PR ...",
  "diagnosticsRef": "art_diagnostics",
  "failureClass": null,
  "metadata": {"providerName": "omnigent", "normalizedStatus": "completed", "captureManifestRef": "art_capture_manifest", "externalStateRef": "art_external_state"}
}
```

Provider-native refs never appear in top-level `outputRefs` (§2).

---

## 15. Native Workflow Chat integration

Product behavior and the browser-safe `WorkflowChatBinding` projection are owned by [Workflow Chat Panel §5](../UI/WorkflowChatPanel.md#5-workflow-chat-binding). The backend resolves the session from Workflow, run, Step Execution, AgentRun, and bridge state; provider, bridge, endpoint, host, runner, credential, and profile identities stay server-side. The native application is the primary renderer, and ordinary messages use the scoped facade rather than Temporal or `SubmitChatInstruction`. The bridge-event routes `GET /api/omnigent/bridge-sessions/{bridge_session_id}/events` and `/stream` are read-only diagnostic APIs.

For terminal work the transcript is read-only. `GET /api/executions/{workflowId}/captured-evidence` returns MoonMind artifact refs, never provider paths. `POST /api/executions/{workflowId}/continue` is admitted only from a terminal source with a stable `idempotencyKey`; it pins the source run and selected evidence under `relationshipType = linked_continuation`, resolves fresh authority through the ordinary create path, and never mutates the source.

### 15.1 Serving the native UI through MoonMind-scoped routes

MoonMind serves native Workflow Chat at `GET /omnigent-ui/workflow-chat/{chatBindingId}[?embedded=1]`; embedded and full-page (**Open in Omnigent**) views share the scoped facade, credentials, and policy. The host adapter presents `/c/{chatBindingId}` and rebases HTTP, SSE, and WebSocket traffic without exposing the upstream server. Terminal reads use the final snapshot, which holds every item or marks a gap. Items are flattened into the native shape, keeping identities, order, and cursors; flat captures stay readable.

The child-session list needs `viewSubagents`. It comes from Omnigent during the session and from the capture manifest afterwards, with reviewed fields and binding-local ids that no route accepts. An undetermined list is an error (503, or 501 if unsupported), never empty; a partial one sets `has_more`.

`window.__MOONMIND_OMNIGENT_CHAT__` carries only the binding id, scoped API and WebSocket bases, presentation mode, read-only state, filtered capabilities with disabled reasons, labels, and a compatibility version.

Served responses carry the CSP from `native_ui_security_headers` (`moonmind/omnigent/native_ui.py`): `frame-ancestors 'self'` when embedded and `'none'` (with `X-Frame-Options: DENY`) full-page, `base-uri 'self'`, `form-action 'self'`, `connect-src 'self'`, and `worker-src 'none'`. `connect-src 'self'` blocks absolute upstream or external URLs that rebasing leaves; it neither scopes same-origin paths nor governs assets, so URL mapping (§4.2) remains the boundary. Documents are `no-store` with `Vary: Cookie` so one caller's bootstrap cannot leak to another; hashed assets are privately cacheable.

`OMNIGENT_NATIVE_UI_ENABLED` (default enabled) and the bridge enable flag are the only serving gates; disabling either fails closed with `omnigent_native_chat_unavailable` and the read-only fallback. The server image or build identity is provenance, not compatibility, so updating to a rebuilt image needs no version pin. Compatibility is the scoped contract (§4.2): the adapter validates the bound session and transcript reads before announcing readiness, so an incompatible build falls back to the read-only surface. Readiness reports serving state under `compatibilityDiagnostics.nativeUi`; §20.5 qualification evidence is release evidence, not a runtime gate.

---

## 16. Security and authentication

- Every request is authenticated and authorized against its Workflow, AgentRun, bridge session, and operation, on every connect and reconnect.
- `chatBindingId` is a lookup key, not a bearer capability; any session id in a request must map exactly to the bound session.
- Mutations retain full audit evidence (§7). In high-security mode, text-bearing sends are scanned and fail closed when enforcement is unavailable.
- Omnigent endpoint credentials never enter browser or Temporal payloads. MoonMind cookies, tokens, CSRF tokens, and internal headers are stripped before forwarding; only allowlisted headers and server-injected credentials go upstream.
- Raw provider events are redacted before persistence.

Authentication is layered: the MoonMind user is authorized by MoonMind, the scoped facade uses a server-side Omnigent credential, and the host uses its host/runner auth profile. No configuration turns a direct upstream browser URL into an authority bypass.

---

## 17. Error classification

| Failure | Class / posture | Notes |
|---|---|---|
| Binding absent or stale | typed unavailable/retry | Never selects another session. |
| Caller unauthorized; session or endpoint substitution | `403`/`409` with audit | Fails closed before upstream without revealing other sessions. |
| Capability or policy denial; scan blocked or unavailable | typed rejection | Redacted findings; no provider send. |
| Native boot or render failure; required transcript denied | visible unavailable state | Never an empty transcript; optional denials stay feature-local. |
| Upstream transport or authentication failure | `integration_error` | Auth requires repair. Retry unconnected requests for 120s; reconcile answered requests. |
| Invalid payload; interrupted request body; first-message digest mismatch | `user_error` | Incomplete Workflow Chat bodies fail with 400 and are never forwarded. |
| Ambiguous `posting`; stream disconnect | `integration_error` | Reconcile instead of reposting. |
| Turn never started | `OMNIGENT_CURRENT_TURN_NOT_STARTED` | `retry_step_execution` (§9.3). |
| Harness never started | Omnigent's code, e.g. `agent_startup_pending` | Ended Codex login becomes `reauthenticate`. |
| Host lost for 180s | `OMNIGENT_SESSION_HOST_LOST` | Retry on a fresh host within the remaining ceiling. |
| Approval unanswered for the stall window | `OMNIGENT_APPROVAL_UNANSWERED` | `do_not_retry`; fix the permission mode or policy it names. |
| Stalled or ambiguous turn | `OMNIGENT_CURRENT_TURN_PROGRESS_STALLED`, `..._TERMINAL_AMBIGUOUS` | Cleanup deferred while work may be live. |
| Harness failure; timeout; provider quota | `execution_error`; `system_error`; quota cooldown | Preserve provider facts and ordinary retries through recovery; `timed_out` stays distinct. |
| Optional harvest failure | result plus diagnostics | Unless `requireFullEvidence`. |
| Required artifact persistence failure | `system_error`; a full or unreachable store past 75 minutes is `OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE` | The bridge row ends; a running turn restarts from the kept workspace, a completed one stops (`do_not_retry`). |

---

## 18. Module boundaries

Bridge code lives in `moonmind/omnigent/`: `bridge_config.py` (configuration), `bridge_store.py` (binding and idempotency store), `bridge_proxy.py` with `api_service/api/routers/omnigent_bridge.py` (facades), `bridge_events.py` (normalizer), `bridge_artifacts.py` (harvest and publication), `session_deletion.py` (receipt-gated deletion), and `native_ui_compat.py` (compatibility map).

## 19. Non-goals

Beyond the §2 principles, the bridge does not turn provider ids or states into Workflow ids or states, let native controls override policy, skip outbound scanning, or blindly repost first messages.

---

## 20. Testing strategy

### 20.1 Unit and policy tests

Unit tests pin the policy rules of §§6–17 and the served adapter's browser constants, sends, and rebasing (§4.2).

### 20.2 Fake Omnigent server tests

A fake server exercises the same policies across message, stream, approval, resource, terminal, reconnect, and first-message-retry flows without a real host.

### 20.3 Browser journey tests

Browser journeys prove the boundary from the user's side: `/workflows/{workflowId}/chat` opens only the bound session, hidden controls are also rejected by direct API calls, altered bindings reach nothing else, terminal Chat has no second composer, and stale readiness signals or replacement bindings cannot revive frames or duplicate mutations.

### 20.4 Stock host smoke tests

Smoke tests against a real unchanged host verify the create-to-cleanup lifecycle, credential separation, no duplicate first message, and audit evidence.

### 20.5 Native Workflow Chat rollout gate

Native Workflow Chat support is qualified by a protected browser-to-stock-host matrix with one journey per claimed support combination; unclaimed combinations appear as `unsupported` with a code-owned reason. Each journey creates a live conversation through `/api/executions` and Temporal and exercises the §20.3 boundaries (including cross-workflow denials), resources, terminal evidence, linked continuation, and release-last cleanup against an unchanged digest-pinned host. Evidence is bound to the exact support-combination identity, and the recorded `supportCombinationKey` must recompute from it, so evidence from one credential authority or host image cannot qualify another.

Every source record carries an observation timestamp, image digests, and one server-owned correlation envelope: `workflowId`, `chatBindingId`, `bridgeSessionId`, `providerSessionId`, and `browserTraceId`. All records in a row share the envelope, and every record's request ids resolve to the row's browser trace. The record kinds and their required facts are defined and validated in `moonmind/omnigent/workflow_chat_acceptance.py`. Each `facadeRequests` record correlates to the bound `providerSessionId`.

The resulting `moonmind.omnigent.workflow-chat-acceptance/v2` artifact binds the source commit, compatibility profile, digests, scenario and route-inventory versions, and a freshness window, with SHA-256 bindings for every evidence channel, including secret-scan results for each raw channel. A bare pass flag, repository-only test, unresolved ref, mutable tag, stale report, self-asserted scan, or omitted combination does not qualify. The builder validates against `--expected-commit`, the provider gate requires the same commit through `MOONMIND_OMNIGENT_SOURCE_COMMIT`, and `test_live_native_workflow_chat_release_matrix` is the release gate.
