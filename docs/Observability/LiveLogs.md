# Live Logs and Session-Aware Run Observability in MoonMind

**Document Class:** Module Contract Specification
Owners: MoonMind Platform

**Related:**
- [`docs/ManagedAgents/CodexCliManagedSessions.md`](../ManagedAgents/CodexCliManagedSessions.md)
- [`docs/Temporal/ManagedAndExternalAgentExecutionModel.md`](../Temporal/ManagedAndExternalAgentExecutionModel.md)
- [`docs/Artifacts/ArtifactPresentationContract.md`](../Artifacts/ArtifactPresentationContract.md)

## 1. Summary

MoonMind treats **Live Logs** as a **session-aware observability timeline**, not as an embedded terminal session and not as a thin tail of `stdout` and `stderr` alone.

For managed agent runs, live visibility is based on:

- durable `stdout` and `stderr` artifact capture
- structured diagnostics
- durable session continuity and control-boundary artifacts when the runtime exposes a managed session plane
- bounded workflow metadata
- optional MoonMind-owned live streaming to the dashboard
- explicit intervention controls that remain separate from logging

With this design:
- **OAuth** uses `xterm.js` plus a MoonMind PTY/WebSocket bridge because OAuth is an interactive terminal flow
- **managed run logs** do **not** use `xterm.js` and do **not** depend on terminal embedding
- **managed sessions** surface continuity events such as epoch boundaries, thread changes, turn lifecycle, approvals, and reset boundaries inside the same operator-visible timeline
- the dashboard shows logs through a MoonMind-native React viewer backed by MoonMind APIs and artifacts (section 10)

This keeps observability deterministic, persistent, auditable, and independent from interactive terminal transport while preserving continuity visibility for the shared managed session plane.

---

## 2. Why the previous live-logs shape no longer fits

The older tmate-oriented design treated observability as a terminal-viewing problem. The first artifact-first redesign replaced that, but stayed **run-centric** and **line-centric**: a run emits `stdout` and `stderr`, MoonMind adds a few `system` annotations, and the dashboard shows a merged tail with optional SSE follow.

The managed session plane has a richer continuity model: one workflow-scoped session container, one active thread per session epoch, a bounded identity (`session_id`, `session_epoch`, `container_id`, `thread_id`, `active_turn_id`), and `clear_session` semantics that write artifacts, increment the epoch, create a new thread, and require a visible boundary. Operator presentation must come from artifacts and bounded workflow metadata rather than container-local state.

Operators therefore need a timeline that also answers which epoch and thread they are looking at, whether the session was cleared, which turn is running, whether a control action or approval was involved, and which continuity artifacts were published.

> **Live Logs is a projection over run observability events.**
>
> It is not the source of truth.

The source of truth remains durable artifacts, bounded workflow metadata, and MoonMind-owned structured observability records.

---

## 3. Core decision

1. **Managed run observability is artifact-first, MoonMind-owned, and session-aware.**
   Every managed run produces durable stdout/stderr artifacts, a diagnostics artifact, continuity and control-boundary artifacts when a managed session plane is active, structured run metadata, and optional live streaming through MoonMind APIs.
2. **Live Logs is a projection over a normalized run observability model.**
3. **Logging is not intervention.** The Live Logs panel is passive observation only.
4. **`xterm.js` is reserved for OAuth and other interactive terminal flows, not for managed run logs.**
5. **Codex session continuity is observable inside Live Logs, but control remains separate.**
6. **Container state is a continuity and performance cache, not durable truth.**

---

## 4. Goals

### 4.1 Primary goals

The observability system should:
- work even when no interactive terminal session exists
- preserve logs, diagnostics, and session continuity facts after the run ends
- support live observation for active runs without making live delivery authoritative
- show session identity and reset boundaries in a way operators can understand quickly
- merge `stdout`, `stderr`, `system`, and session-plane events into one coherent timeline
- survive reconnects, refreshes, and temporary disconnects
- avoid dependence on terminal relays, browser attachment, or container-local scrollback

### 4.2 Non-goals

This system does not aim to:
- provide shell access for ordinary workflow runs
- mirror the raw Codex App Server protocol 1:1 into the browser
- make logs depend on container-local databases or runtime home directories as durable truth
- replace provider-native intervention channels
- provide distributed full-text log indexing
- implement a terminal-grade durable replay buffer for every transient event
- introduce cross-workflow session reuse or a generic runtime marketplace

---

## 5. User experience

## 5.1 Workflow detail page

The workflow detail page includes an **Observability** section with **Live Logs**, **Stdout**, **Stderr**, **Diagnostics**, and **Artifacts** panels. A separate continuity drill-down (section 5.6) exists, but Live Logs still inlines the most important session-plane milestones so operators do not jump between unrelated views.

The default operator workflow is:
1. open workflow
2. inspect the relevant expanded step row in the Steps section
3. open Live Logs for that step's managed run when `agentRunId` is present
4. inspect the current session snapshot shown at the top of the panel
5. read the merged session-aware timeline
6. inspect Stdout, Stderr, Diagnostics, or continuity artifacts as needed
7. use separate intervention controls if action is required

Logs and Diagnostics open inside the expanded step when a step row has `agentRunId`. Workflow-level panels remain valid for top-level managed runs, but step-contextual consumption is the primary flow for plan-driven work.

## 5.2 Live Logs panel

The Live Logs panel is a MoonMind-native log viewer, not an embedded terminal.

Behavior:
- initially loads the most recent visible content from MoonMind APIs; **initial visible content must not depend on SSE success**
- prefers the structured observability timeline and falls back to the artifact-backed merged tail for historical or partially captured runs
- upgrades to a live stream only when the run is active and live streaming is supported
- shows provenance per row, including `stdout`, `stderr`, `system`, and session-plane events
- shows the latest session snapshot in the panel header (`session_id`, `session_epoch`, `container_id`, `thread_id`, `active_turn_id` when available); the snapshot is for orientation only and must not imply that container-local state is authoritative
- for managed sessions, receives in-flight rollout-derived output while `send_turn` is still running, including assistant messages, tool-call markers, and tool-call output
- renders epoch and reset boundaries as explicit banners and approval rows distinctly from raw output, rather than burying them as plain text
- can reconnect from the last known `sequence`; resume is best-effort and artifacts remain the durable fallback
- stops streaming when collapsed or when the tab is backgrounded
- **ended runs never attempt a live-stream connection**; the final artifact-backed timeline and the Stdout, Stderr, Diagnostics, and continuity surfaces remain available

## 5.3 Timeline row types

The merged timeline carries:
- output rows for `stdout` and `stderr`
- `system` annotations from MoonMind supervision
- session lifecycle rows such as `session_started`, `session_resumed`, `session_cleared`, and `session_terminated`
- turn lifecycle rows such as `turn_started`, `turn_completed`, `turn_failed`, and `turn_interrupted`
- managed-session output derived from visible rollout entries: the text is appended to the `stdout`/`stderr` capture, and assistant-message, tool-call, and turn milestones are recorded as normalized events rather than raw provider transcript records
- approval rows such as `approval_requested` and `approval_resolved`
- continuity publication rows such as `summary_published`, `checkpoint_published`, and `reset_boundary_published`

The viewer may badge these rows differently, but they remain one chronological timeline ordered by the shared run-global `sequence`.

## 5.4 Stdout and Stderr panels

These are artifact-backed viewers for the individual streams, with wrap, copy, and download of the full stream artifact.

## 5.5 Diagnostics panel

Diagnostics shows structured metadata: run status, exit code, duration, failure class, timestamps, parsed warnings or errors, rate-limit detection, artifact refs, the latest session snapshot and continuity refs, and a summary.

## 5.6 Continuity drill-down

The Session Continuity panel shows richer session artifacts (latest summary, checkpoint, control event, and reset boundary) from `GET /api/agent-runs/{agentRunId}/artifact-sessions/{sessionId}`. It is separate from Live Logs transport and is not a replacement for inline Live Logs observability.

---

## 6. Architectural model

## 6.1 Observation plane

The observation plane owns passive visibility: the launcher, supervisor, managed session adapter, log and session-event capture, diagnostics builder, continuity artifact publisher, structured event writer, live log stream publisher, dashboard observability APIs, and artifact-backed log retrieval.

## 6.2 Control plane

The control plane owns intervention: Temporal signals and updates, provider-native messaging and control adapters, approvals, and the audit trail for intervention actions.

## 6.3 OAuth plane

OAuth uses `xterm.js`, the OAuth PTY/WebSocket bridge, and a short-lived auth container because it is interactive. That plane remains separate from the managed-run log viewer.

## 6.4 Cross-process transport boundary

`RuntimeLogStreamer` publishes through `SpoolLogPublisher` in `moonmind/observability/transport.py`, appending events to `live_streams.spool` under the run workspace. The `GET /api/agent-runs/{id}/logs/stream` route tails that file through `SpoolLogReader`. The shared spool carries events across the runtime producer and API process boundary, including cursor-based reconnection; an API-local in-memory publisher would lose events produced in the worker process.

Transport safeguards:
- spool reads and appends pin every directory component and reject symlink or special-file endpoints; appends also reject hardlinks, and readers retain partial records until a complete newline-delimited event arrives
- managed-session snapshots and finalization redact raw stream captures up to 64 MiB; oversized streams publish a bounded truncation message and diagnostics recording the source size and zero retained content, preserving source logs and their original byte offsets; unreadable or unsafe streams publish an explicit unavailability annotation and retain the previous offsets

## 6.5 Projection model

MoonMind standardizes on one normalized event model. Operator surfaces are projections over it:
- **Live Logs** → merged timeline projection
- **Stdout** / **Stderr** → filtered raw stream projections
- **Diagnostics** → structured summary projection
- **Continuity drill-down** → session artifact projection

This avoids separate ad hoc observability contracts for each panel.

---

## 7. Canonical observability contract

## 7.1 Durable truth

Every managed run must produce durable observability outputs:
- `stdout_artifact_ref`
- `stderr_artifact_ref`
- `diagnostics_ref`
- optional `merged_log_artifact_ref`
- `observability_events_ref` for structured history (section 13.2)
- durable session continuity artifacts such as `session.summary`, `session.checkpoint`, `session.control_event`, and `session.reset_boundary`
- structured run summary metadata and a bounded session snapshot

Artifacts and bounded metadata are authoritative. They must support recovery, audit, and operator presentation even when the browser never connected, the live stream failed, the container was restarted, or container-local state was lost. Historical presentation must not depend on in-memory container state, container-local thread databases, terminal scrollback, or runtime home directories.

## 7.2 Optional live observability outputs

The run record's `live_stream_capable`, `last_log_offset`, and `last_log_at` are non-authoritative convenience metadata; the summary derives `supportsLiveStreaming` and `liveStreamStatus` from them (section 12.1).

## 7.3 Session snapshot metadata

The observability summary exposes the latest known session snapshot when available (section 12.1). It is for operator orientation and UI rendering and must not imply that container-local state is authoritative.

## 7.4 Canonical event model

The normalized payload is a MoonMind-owned record, `RunObservabilityEvent`, with its kind vocabulary in `ObservabilityEventKind` (`moonmind/schemas/agent_runtime_models.py`). Each event carries `sequence`, `stream` (`stdout`, `stderr`, `system`, or `session`), `timestamp`, `text`, and optional `offset`, `kind`, session-plane fields (`sessionId`, `sessionEpoch`, `containerId`, `threadId`, `turnId`, `activeTurnId`), and compact `metadata`.

Kinds fall into output chunks, MoonMind `system` annotations, session lifecycle, turn lifecycle, assistant and tool-call progress, approvals, and continuity publication.

Rules:
- `sequence` is a run-global monotonically increasing namespace shared across all streams and event kinds
- `text` remains the raw display text used by the timeline
- `kind` carries semantic meaning for presentation and filtering
- session-plane fields are optional so older and historical runs can still render
- new fields must be additive so clients that only understand `sequence`, `stream`, `offset`, `timestamp`, and `text` degrade safely
- `metadata` rejects raw credential keys and provider-native payloads; it carries MoonMind-normalized artifact refs

## 7.5 Event classes

`system` annotations cover supervisor lifecycle, fallback and degradation, and persistence and diagnostics notices. Every other class has explicit kinds in `ObservabilityEventKind`; a `system` annotation must not stand in for one of them.

## 7.6 Merged-tail contract

`GET /api/agent-runs/{id}/logs/merged` returns the first available source:
1. the durable structured event journal
2. renderable chunks in the live spool
3. a pre-built `merged_log_artifact_ref`
4. a legacy `logArtifactRef`
5. labeled `stdout`/`stderr` concatenation with diagnostics annotations and an explicit notice that chronological ordering is unavailable

Synthesized responses report their source in `X-Merged-Order-Source`. Journal and spool output is ordered by the run-global `sequence` and may include every stream; partial artifacts still return whatever was durably captured.

---

## 8. Managed session integration

## 8.1 Session-plane ownership

The managed session plane adapts provider-native session activity into MoonMind-owned continuity artifacts, bounded session snapshot updates, and normalized observability events. The browser must not depend on raw provider-native protocol payloads.

## 8.2 Stable MoonMind control vocabulary

The stable control vocabulary is `start_session`, `resume_session`, `send_turn`, `interrupt_turn`, `clear_session`, `cancel_session`, and `terminate_session`. These actions belong to the control plane; their observable consequences also appear in the observation plane as passive rows and artifacts.

## 8.3 Clear / reset semantics in observability

`clear_session` is not a terminal slash-command emulation. Its observability contract is:
1. write a `session.control_event` artifact
2. write a `session.reset_boundary` artifact
3. increment `session_epoch`
4. start a new Codex thread inside the same container
5. clear `active_turn_id`
6. emit timeline rows that make the boundary obvious

Clear/reset preserves `session_id` and `container_id` and requires a new `thread_id`. Live Logs and API consumers must present the new epoch boundary explicitly in both historical and live views.

## 8.4 Session event mapping guidance

The normalized stream represents at least:
- `start_session` → `session_started`
- `resume_session` → `session_resumed`
- `send_turn` → `turn_started`
- `interrupt_turn` → `turn_interrupted`
- successful turn completion → `turn_completed`
- completed turn with no assistant output → `empty_assistant_turn_detected`
- `clear_session` → `session_cleared` plus `reset_boundary_published`
- continuity artifact publication → `summary_published` or `checkpoint_published`
- approval-required workflow pauses → `approval_requested`
- approval resolution → `approval_resolved`

The adapter may use Codex App Server or another internal harness behind the boundary, but the browser contract remains normalized and stable.

---

## 9. Runtime execution model

## 9.1 Launcher

The launcher starts managed agent runs using the managed runtime model for that provider. Raw subprocess-based runs use direct pipe capture (`stdout=PIPE`, `stderr=PIPE`). For managed sessions, the launcher and session-plane runtime still durably capture raw `stdout` and `stderr` from the managed environment where applicable. The managed path must not depend on tmate wrapping for observability.

## 9.2 Supervisor and session adapter

The supervisor/session adapter drains `stdout` and `stderr` concurrently where those streams exist, observes session and turn lifecycle, handles heartbeats, timeouts, and exit classification, generates diagnostics, persists final state, updates `last_log_at`, `last_log_offset`, and the bounded session snapshot, emits useful `system` annotations, and hands live chunks and session events to the shared transport boundary.

## 9.3 Capture pipeline

For each observed output chunk or lifecycle event:
1. append to durable storage, spool, or event journal
2. update artifact-building state
3. update bounded run/session summary metadata
4. optionally publish to live subscribers via the shared transport boundary
5. update stream metadata such as `last_log_at` and `last_log_offset`

**Durability comes first. Live publication is secondary.** Live publication failure must never break artifact persistence, continuity artifact publication, or run completion.

## 9.4 MoonMind-owned system annotations

MoonMind-generated `system` annotations add operator value without paraphrasing raw process output, and they stay separate from the raw `stdout` and `stderr` artifacts. Good uses: run lifecycle transitions, workspace preparation outcomes, first-output visibility, inactivity and fallback behavior, degradation notices, diagnostics persistence, session boundary explanation, and approval wait explanation.

Do not use `system` annotations to simulate model reasoning, paraphrase normal `stdout` or `stderr`, spam heartbeats with no operator value, or replace explicit session-plane event kinds.

---

## 10. Selected implementation baseline

"MoonMind-native log viewer" means a MoonMind-owned UI and API surface built on a few explicit libraries, not a terminal emulator and not a third-party hosted logging product.

### 10.1 Backend event tools

- direct subprocess pipe capture for managed-agent `stdout` and `stderr`
- `RuntimeLogStreamer` (`moonmind/workflows/temporal/runtime/log_streamer.py`) for MoonMind-owned `system` and session events
- structured continuity artifacts for session-plane milestones
- OpenTelemetry for trace and metric correlation
- FastAPI streaming responses for SSE delivery

#### Rule: `stdout` and `stderr` are not application logs

Managed-agent output remains direct pipe capture from the launched process. MoonMind must not transform it into framework-owned application logs (such as `structlog` records) before persistence, because doing so risks losing byte-order fidelity and raw stream separation, introduces formatting noise, and makes artifact replay differ from the original process output.

### 10.2 Frontend viewer foundation

The Live Logs panel (`LiveLogsPanel` in `frontend/src/entrypoints/workflow-detail.tsx`) is a native React component using:
- `react-virtuoso` for virtualized rendering of long and growing timelines
- `anser` for ANSI parsing into styled spans
- browser `EventSource` for SSE live follow mode
- TanStack Query for initial fetches, fallback retrieval, and cache invalidation

These are preferred over terminal or editor widgets because the panel is a passive observability surface, not an interactive shell or code editor.

### 10.3 Rendering contract

The API is authoritative for raw text and event identity; the UI owns presentation. Each live or fetched record carries `sequence`, `stream`, `kind`, `offset`, `timestamp`, `text`, and optional session snapshot fields. The backend does not send pre-rendered HTML log fragments.

### 10.4 Viewer capability requirements

The viewer supports follow-tail mode, reconnect from the last sequence, wrap toggle, copy and download, per-row provenance, artifact-backed initial load and fallback, and explicit epoch boundary rendering.

---

## 11. Live streaming design

## 11.1 Transport

Live delivery uses MoonMind-owned **Server-Sent Events**. SSE is sufficient for one-way observability.

## 11.2 Stream endpoint

`GET /api/agent-runs/{id}/logs/stream?since=<sequence>`

Each SSE `data:` frame is one `RunObservabilityEvent` serialized with camelCase aliases and null fields omitted, for example:

```json
{
  "runId": "run_123",
  "sequence": 42,
  "timestamp": "2026-04-08T20:14:03Z",
  "stream": "session",
  "kind": "reset_boundary_published",
  "text": "Session cleared. Starting epoch 3 on a new Codex thread.",
  "sessionId": "sess_abc",
  "sessionEpoch": 3,
  "containerId": "ctr_123",
  "threadId": "thread_789",
  "metadata": {"previousThreadId": "thread_456"}
}
```

HTTP behavior:
- **active, streaming-capable run**: `200 text/event-stream`; without `since` the stream starts at the current end of the spool
- **ended run**: `410`; the caller uses artifact retrieval and must not reconnect
- **run not capable of live streaming**: `400`; the caller uses artifact retrieval
- **workspace unavailable**: `500`; the caller falls back to artifact-backed mode

## 11.3 Reconnect behavior

The canonical resume cursor is the run-global `sequence`. The server ends every live stream when its five-minute operator admission expires, even on an active run, so drops are routine. Both dashboard log panels stream through `frontend/src/lib/resumableEventStream.ts`, which reopens a dropped stream on an active run with `since=<last shown sequence>` under bounded backoff. An event, or a connection that stays open long enough, restores the attempt budget, so quiet steps keep streaming and an instantly failing stream still gives up. A terminal run or bridge `terminal` event ends the stream without reconnecting. **Resume is best-effort**: it works while the spool still holds the events; otherwise artifacts and structured history define what happened.

The read-only bridge session panel reads only the newest page of its event journal (`tail=true`), loads earlier pages on request (`before=<oldest shown sequence>`), and streams after the newest shown sequence, so a long session shows promptly and holds a bounded window. A page with nothing retained before it names the expired range below it, even when retention passed the requested position after the panel opened. When the journal no longer holds the resume position, the stream sends `retention_gap` and closes; the panel shows the missing range once and resumes from the earliest retained event rather than retrying the expired one. After a hidden tab, or a run that finished before its stream did, it reads only the events after the newest shown one, with the terminal envelope; more than a page behind, it jumps to the newest page and leaves the rest to earlier pages.

---

## 12. Artifact-backed observability APIs

MoonMind-owned backend APIs in `api_service/api/routers/agent_runs.py` are the observability architecture; the old `web_ro`-style terminal design is not.

## 12.1 Observability summary

`GET /api/agent-runs/{id}/observability-summary` returns `{"summary": ...}` with the run record's camelCase fields (status, artifact refs, `lastLogAt`, `lastLogOffset`, session fields) plus:
- `supportsLiveStreaming` and `liveStreamStatus` (`available`, `ended`, `unavailable`)
- `sessionSnapshot`: session identity, status, and the latest summary, checkpoint, control-event, and reset-boundary refs
- `interventionCapabilities`: which session controls (`sendFollowUp`, `clearSession`, `interruptTurn`, `cancelSession`) the current session state allows

A terminal run reports `liveStreamStatus: ended` and `supportsLiveStreaming: false`, and its artifact refs remain queryable. A run that cannot stream reports `unavailable`, and the UI goes straight to artifact-backed retrieval. Missing artifacts are `null` refs; the UI shows whatever is available.

## 12.2 Structured observability events

`GET /api/agent-runs/{id}/observability/events` is the preferred initial-load surface for the timeline. It accepts `since` and `before` (exclusive sequence bounds), `limit` (default 500, maximum 5000), `tail`, and repeatable `stream`, `kind`, `sessionEpoch`, and `threadId` filters, and returns `events`, `truncated`, and `sessionSnapshot`. A page holds the oldest matching events, or the newest with `tail=true`; `truncated` means matching events exist outside the page. The artifact fallback numbers every chunk `0` and keeps only the newest `limit` 64 KiB chunks of each stream, so sequence bounds cannot page it, and it sets `truncated` when it dropped the start of a stream.

Historical reads come from durable storage or artifacts, not only from the transient live stream. Runs that predate structured event persistence fall back to the merged-tail path.

## 12.3 Stream retrieval

`GET /api/agent-runs/{id}/logs/stdout` and `/logs/stderr` serve the full durable stream artifact (also used for download), returning `404` when it is missing. `/logs/merged` follows section 7.6. Ended runs use these endpoints with no stream connection, and partial artifacts return whatever has been durably captured.

## 12.4 Diagnostics retrieval

`GET /api/agent-runs/{id}/diagnostics` serves the diagnostics artifact.

## 12.5 Session continuity retrieval

`GET /api/agent-runs/{agentRunId}/artifact-sessions/{sessionId}` serves the workflow-scoped session's durable continuity projection, and `POST .../control` submits session controls. Both stay separate from Live Logs transport.

---

## 13. Data model changes

## 13.1 Managed run record

`ManagedRunRecord` (`moonmind/schemas/agent_runtime_models.py`) treats `stdout`, `stderr`, merged and legacy log refs, diagnostics, structured-history ref, live-stream capability and offsets, and the session identity fields as first-class observability fields. It is a bounded summary record, not the full event history; latest continuity refs come from the managed session record.

## 13.2 Structured observability history

`RuntimeLogStreamer` persists structured history as an append-only `observability.events.jsonl` artifact referenced by `observability_events_ref`. It is ordered by run-global `sequence`, supports bounded historical reads, supports reconstruction after live-stream loss or process restart, and coexists with the shared spool used for active live streaming.

## 13.3 Legacy live-session model

Terminal-relay metadata (`attachRo`, `webRo`, socket paths) and the `/api/agent-runs/{agentRunId}/live-session*` routes are not part of managed-run observability. Historical runs that only persisted a legacy `logArtifactRef` degrade through the read-only merged-log fallback rather than through terminal relays.

---

## 14. MoonMind dashboard behavior

## 14.1 Default collapsed state

The Live Logs panel defaults to collapsed with no active stream. **No live-stream connection is made while the panel is collapsed.**

## 14.2 On open

When the panel opens:
1. fetch the observability summary
2. fetch the newest page of structured observability events, because the end of a finished run's log is where its failure usually is; when older events exist, say so above the log, offer **Load earlier output** (`tail=true&before=<oldest loaded sequence>`) when the events can be paged by sequence, and link the full download
3. fetch the merged tail only when structured history is unavailable or empty
4. render initial visible content immediately, aiming for under 2 seconds
5. if streaming is supported and the run is active, connect to the live stream from the last loaded `sequence`
6. show loading state only during initial fetch/connect

If the summary indicates `supportsLiveStreaming: false` or `liveStreamStatus: ended`, skip the live connection entirely.

## 14.3 States

Viewer states are `not_available` (no content and no stream yet), `starting` (summary or initial content loading), `live` (connected and receiving events), `reconnecting` (the stream dropped on an active run and is reopening), `ended` (terminal or non-streaming run showing durable content), and `error` (initial fetch failed or every reconnect attempt failed, shown as Disconnected; the viewer keeps or falls back to durable content).

## 14.4 Panel lifecycle rules

- **collapsed**: no connection, no background streaming
- **open + active run**: fetch initial content, then connect stream
- **open + ended run**: fetch initial content only; never connect stream
- **collapse**: disconnect immediately
- **background tab**: disconnect; reconnect on foreground only if the panel is open and the run is still active
- **stream drop**: on an active run, reconnect from the last sequence; show Disconnected only after the attempts run out, and never leave the panel blank or erase visible history

## 14.5 Feature flag

`MOONMIND_LOG_STREAMING_ENABLED` (default `true`) reaches the dashboard as `logStreamingEnabled`. It is the only Live Logs switch: structured history always loads first, and the merged tail serves only when history is unavailable or empty.

---

## 15. Intervention separation

The earlier live-workflow-management model blended live output and terminal handoff under shared session infrastructure. They stay split:

- **Live Logs** is passive only.
- **Session Continuity** shows read-only continuity artifacts plus the session controls that `interventionCapabilities` allow.
- **Workflow actions** (pause, resume, reject, cancel) come from the workflow actions menu; the Intervention panel shows their audit history.

Controls map to workflow signals, updates, or provider-native control channels, never to terminal access. Any debug session for managed runs must be opt-in, secondary, capability-gated, and never the source of truth for logs, continuity, or diagnosis.
