# Workflow Scheduling Guide

**Owner:** MoonMind Platform
**Audience:** Backend developers, UI developers, operators

## 1. Purpose

This guide covers how to start Temporal workflows at a specific time and how to create recurring schedules. It addresses both the backend API contracts and the MoonMind dashboard experience for each pattern.

## 2. Related Docs

- [TemporalArchitecture.md](TemporalArchitecture.md) — platform foundation and Temporal architecture
- [WorkflowTypeCatalogAndLifecycle.md](WorkflowTypeCatalogAndLifecycle.md) — workflow types, state model, update/signal contracts
- [WorkflowConsoleArchitecture.md](../UI/WorkflowConsoleArchitecture.md) — workflow console source model, route map, schedule source config
- [WorkflowExecutionProductModel.md](WorkflowExecutionProductModel.md) — canonical Workflow Execution product model
- [VisibilityAndUiQueryModel.md](VisibilityAndUiQueryModel.md) — query model and status mapping
- [ActivityCatalogAndWorkerTopology.md](ActivityCatalogAndWorkerTopology.md) — activity routing and worker fleet

---

## 3. Scheduling Patterns Overview

MoonMind supports three scheduling patterns for workflow execution:

| Pattern | Use Case | Backend Mechanism | UI Surface |
| --- | --- | --- | --- |
| **Immediate execution** | Run a workflow right now | `POST /api/executions` (no `schedule`) | `/workflows/new` → Submit |
| **Deferred one-time execution** | Run a workflow once at a specific future time | `POST /api/executions` with `schedule.mode=once` | `/workflows/new` → Schedule panel → "Run Once At" |
| **Recurring schedule** | Run a workflow on a repeating cadence | Temporal Schedule object | `/workflows/new` → Schedule panel → "Recurring" |

---

## 4. Temporal-Managed Scheduling (Canonical)

This section describes the canonical scheduling mechanisms for Temporal-managed workflows. These are the preferred paths for all new scheduling work.

### 4.1 One-Time Deferred Execution (workflow-level delay)

Conceptually, Temporal's `start_delay` parameter on `client.start_workflow()` is the canonical way to implement one-time deferred execution. **MoonMind's current implementation does not use `start_delay`** for `MoonMind.UserWorkflow` workflows. Instead, it starts the workflow immediately and passes the scheduled time into the workflow, which then waits internally until that time before doing any work.

When a deferred one-time execution is created:

- Temporal creates the workflow execution record immediately.
- The workflow is dispatched to the task queue as soon as a worker is available (there is no server-side `start_delay` deferring dispatch).
- The workflow code acquires a worker slot and then waits/sleeps until the `scheduledFor` time before executing any business logic.
- The workflow is visible in Temporal Visibility and the dashboard immediately.
- Cancellation before the scheduled time stops further work, but the Temporal execution has already been started (and may appear as `RUNNING` while idle).
- The detail page should show a "Scheduled to run at {time}" banner even though the underlying execution is already started and waiting.

#### Backend behavior

1. API validates `scheduledFor` is a valid future UTC timestamp.
2. API includes `scheduledFor` in the workflow input/payload (e.g., as part of the `MoonMind.UserWorkflow` options).
3. API calls `TemporalClientAdapter.start_workflow()` **without** the `start_delay` parameter.
4. The workflow implementation's first step is to wait/sleep until `scheduledFor` before performing any activities or emitting user-visible side effects.
5. The execution record can expose `mm_state=scheduled` until the start time for UI purposes, even though Temporal sees the execution as started and idle.
6. In the dashboard, it appears in the workflow list with `dashboardStatus=queued` / "Scheduled" until `scheduledFor`, then transitions to the appropriate running/completed status.

#### Response

```json
{
 "workflowId": "mm:01HX...",
 "runId": "temporal-run-uuid",
 "workflowType": "MoonMind.UserWorkflow",
 "state": "scheduled",
 "scheduledFor": "2026-03-19T02:00:00Z",
 "title": "Fix auth bug in login page",
 "startedAt": null,
 "redirectPath": "/workflows/mm:01HX...?source=temporal"
}
```

#### Workflow identity rule

For Temporal-backed deferred executions:

- `taskId == workflowId`
- the workflow execution appears in list views immediately with `state=scheduled` and `dashboardStatus=queued`
- the detail page anchors to `taskId == workflowId`

### 4.2 Recurring Schedules (Temporal Schedules)

The canonical mechanism for recurring workflow execution is **Temporal Schedules**.

Temporal Schedules are the authoritative recurring scheduling system for Temporal-managed workflows. They replace cron/beat-style external schedulers for Temporal-driven flows.

#### What a Temporal Schedule does

- defines a cron-like cadence
- starts a new workflow execution each time the schedule fires
- provides overlap, catchup, and jitter policies
- is manageable via Temporal CLI and API
- is visible in the Temporal UI and queryable through Temporal APIs

#### Backend behavior

1. API validates the cron expression, timezone, and policy.
2. API creates a Temporal Schedule object that starts a workflow execution on each cadence tick.
3. Each triggered workflow appears in Temporal Visibility as a normal execution with `mm_state=initializing` (or `scheduled` if `start_delay` is applied per-run).

#### Scheduled GitHub Actions dispatch

Use the **GitHub Actions dispatch** preset for a standalone native Tool schedule, not an agent or shell command. Select an existing repository connection authorized for `actions_dispatch` (GitHub Actions write, which also permits reading the run), its repository ID/name, workflow ID/path, fixed ref, slot timezone and typed inputs. Do not put credentials in these inputs; the receiving workflow owns its secrets. The receiving GitHub workflow must explicitly declare `plan_only`, `expected_at`, `logical_slot` and `run_name` inputs and set its run name to the exact `run_name` input. It must enforce non-publishing mode itself. The scheduled occurrence supplies the expected UTC time and local-date slot; an authored input cannot override either.

Create a disabled or temporary plan-only schedule and use **Run now** plus a scheduled plan-only occurrence to qualify the real credential and receiving workflow before any production cutover. Run now cannot dispatch publishing mode. A publishing schedule requires overlap skip, one concurrent run, catchup last, and no jitter. Disable the other production clock before enabling publishing and retain its rollback configuration. The receiving workflow must preserve its own duplicate and publishing guards.

An exclusive effect is recorded on the scheduler's occurrence before sending a dispatch. The exact returned run ID is retained when available. A lost acknowledgement, unavailable evidence or ambiguous match stays uncertain and subsequent activity retries only reconcile that occurrence; an empty run listing never authorizes another POST. Results record the scheduled and actual Temporal start, GitHub creation time, actor and run status. An accepted dispatch is not a successful build.

#### Schedule policy options

| Policy | Description | Default |
| --- | --- | --- |
| `overlap` | `skip` prevents new runs while previous is active; `allow` permits concurrent | `skip` |
| `catchup` | `none` skips missed runs; `last` runs only the most recent; `all` backtracks | `last` |
| `jitter` | Random delay added to dispatch time to avoid thundering herd | `0` |

#### API endpoints for recurring schedules

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/recurring-workflows` | List schedule definitions |
| `POST` | `/api/recurring-workflows` | Create a new schedule |
| `GET` | `/api/recurring-workflows/{id}` | Get schedule detail |
| `PATCH` | `/api/recurring-workflows/{id}` | Update schedule |
| `POST` | `/api/recurring-workflows/{id}/run` | Trigger immediate manual run |
| `GET` | `/api/recurring-workflows/{id}/runs` | List run history |
| `DELETE` | `/api/recurring-workflows/{id}` | Delete schedule and stop future dispatch |

#### Create payload

```json
{
 "name": "Nightly code scan",
 "description": "Run a security scan every night at 2 AM",
 "enabled": true,
 "cron": "0 2 * * *",
 "timezone": "America/Los_Angeles",
 "scopeType": "personal",
 "target": {
 "workflowType": "MoonMind.UserWorkflow",
 "initialParameters": {
 "runtime": "claude_code",
 "model": "gemini-2.5-pro",
 "repository": "MoonLadderStudios/MoonMind"
 }
 },
 "policy": {
 "overlap": "skip",
 "catchup": "last",
 "jitterSeconds": 30
 }
}
```

#### Key fields

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `name` | `string` | Yes | Human-readable schedule name |
| `description` | `string` | No | Optional description |
| `enabled` | `bool` | No (default: `true`) | Whether the schedule is active |
| `cron` | `string` | Yes | Standard 5-field cron expression |
| `timezone` | `string` | No (default: `UTC`) | IANA timezone name |
| `scopeType` | `"personal"` or `"global"` | No (default: `"personal"`) | Accepted for older clients; grants nothing |
| `target` | `object` | Yes | Target configuration |
| `target.workflowType` | `string` | Yes | Workflow type to start (e.g., `MoonMind.UserWorkflow`) |
| `target.initialParameters` | `object` | No | Runtime, model, effort, repository, publish mode |
| `policy` | `object` | No | Overlap, catchup, jitter policies |

#### Response

```json
{
 "scheduled": true,
 "definitionId": "def-uuid-123",
 "name": "Nightly code scan",
 "cron": "0 2 * * *",
 "timezone": "America/Los_Angeles",
 "nextRunAt": "2026-03-19T09:00:00Z",
 "redirectPath": "/schedules/def-uuid-123"
}
```

#### Ownership

Only a schedule's owner can see, edit, or trigger it. Anyone else gets the same
"not found" as for a missing id.

---

## 5. One-Time Workflow Execution (Immediate)

### 5.1 Concept

A one-time execution starts a single Temporal workflow and runs it through to completion. This is the standard path for ad-hoc workflow executions — the user submits a request and MoonMind starts a `MoonMind.UserWorkflow` workflow. (New `MoonMind.ManifestIngest` launches are rejected; old rows stay readable as replay/drain evidence.)

### 5.2 Backend: Starting a One-Time Workflow

#### API Endpoint

```
POST /api/executions
```

#### Request Payload

```json
{
 "workflowType": "MoonMind.UserWorkflow",
 "title": "Fix auth bug in login page",
 "inputArtifactRef": "art_abc123",
 "planArtifactRef": null,
 "manifestArtifactRef": null,
 "failurePolicy": null,
 "initialParameters": {
 "runtime": "claude_code",
 "model": "gemini-2.5-pro",
 "effort": "high",
 "repository": "MoonLadderStudios/MoonMind",
 "publishMode": "pr"
 },
 "idempotencyKey": null
}
```

**Key fields:**

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `workflowType` | `string` | Yes | `MoonMind.UserWorkflow` (`MoonMind.ManifestIngest` is rejected) |
| `title` | `string` | No | Human-readable title for the execution |
| `inputArtifactRef` | `string` | No | Reference to input artifact containing instructions |
| `planArtifactRef` | `string` | No | Pre-computed plan artifact |
| `manifestArtifactRef` | `string` | No | Historical-only: ignored for new launches; old ManifestIngest payloads parse but are rejected with the retirement error |
| `failurePolicy` | `string` | No | `"fail_fast"` or `"continue"` |
| `initialParameters` | `object` | No | Runtime, model, effort, repository, publish mode |
| `idempotencyKey` | `string` | No | Prevents duplicate starts |
| `schedule` | `object` | No | **Scheduling parameters** (see Section 4) |

#### What Happens on the Backend

1. **API service** receives the request, authenticates the caller, and validates the payload.
2. **If `schedule` is absent or null**, the execution starts immediately:
 - **`TemporalExecutionService.create_execution()`** generates a workflow ID (`mm:<uuid>`), persists a `TemporalExecutionRecord` in Postgres, and calls `TemporalClientAdapter.start_workflow()`.
 - **`TemporalClientAdapter.start_workflow()`** calls the Temporal SDK's `client.start_workflow()` with the workflow type, ID, task queue (`mm.workflow`), memo (title, summary), and search attributes (`mm_owner_id`, `mm_owner_type`, `mm_state`, `mm_entry`, `mm_updated_at`).
 - The **workflow worker** picks up the execution and drives it through the lifecycle: `initializing → planning → executing → finalizing → completed/failed`.
3. **If `schedule` is present**, the API routes to the scheduling path instead (see Section 4).

#### Response (Immediate Execution)

```json
{
 "workflowId": "mm:01HX...",
 "runId": "temporal-run-uuid",
 "workflowType": "MoonMind.UserWorkflow",
 "state": "initializing",
 "title": "Fix auth bug in login page",
 "startedAt": "2026-03-18T21:48:00Z"
}
```

### 5.3 MoonMind dashboard: Submitting a One-Time Workflow

#### Route

```
/workflows/new
```

#### User Flow

1. User chooses **Create** in the dashboard header.
2. The submit form offers:
 - **Instructions** text area
 - **Harness** and **Provider Profile** selectors
 - **Tier**, **Model**, and **Effort** selection (Provider Profile defaults pre-populated)
 - **Repository** field
 - **Publish mode** (PR, direct commit, etc.)
 - **Attachments** (images, context files)
 - Optional **Action** per step: a skill or preset in place of custom instructions
 - **Schedule** panel (see Section 5.4 for details)
3. User clicks **Submit** (or **Schedule** when scheduling is configured).
4. The dashboard sends the request to the backend create endpoint. The backend determines the workflow type and handles scheduling if specified.
5. On success:
 - **Immediate execution:** redirect to `/workflows/{workflowId}?source=temporal`
 - **Deferred one-time execution:** redirect to `/workflows/{workflowId}?source=temporal` (shows scheduled banner)
 - **Recurring schedule:** redirect to `/schedules/{definitionId}`

#### Key UI Rules

- The UI does **not** offer a "Temporal" runtime option — Temporal is the orchestration substrate, not a runtime choice.
- The backend decides the workflow type and execution routing.
- For Temporal-backed executions, `taskId == workflowId`.
- After redirect, the detail page shows real-time status via polling.

### 5.4 MoonMind dashboard: Schedule Panel on Submit Form

The submit form at `/workflows/new` adds a **Schedule** panel that lets the user choose between immediate, deferred, and recurring execution.

#### UI Layout

The schedule panel appears below the main workflow fields and above the submit button:

```
┌─────────────────────────────────────────┐
│ When to run │
│ │
│ ( • ) Run immediately │
│ ( ) Schedule for later │
│ ( ) Set up recurring schedule │
│ │
│ ─── Shown when "Schedule for later" ── │
│ Date: [____-__-__] │
│ Time: [__:__] Timezone: [_________▾] │
│ │
│ ── Shown when "Recurring schedule" ── │
│ Schedule name: [____________________] │
│ Cron: [_______] Timezone: [________▾] │
│ Preview: "Every weekday at 9:00 AM" │
│ │
└─────────────────────────────────────────┘
│ [ Submit ] or [ Schedule ] │
```

#### Behavior per Selection

| Selection | Submit button label | API payload | Redirect |
| --- | --- | --- | --- |
| **Run immediately** | "Submit" | No `schedule` field | `/workflows/{workflowId}?source=temporal` |
| **Schedule for later** | "Schedule" | `schedule: { mode: "once", scheduledFor: "..." }` | `/workflows/{workflowId}?source=temporal` (shows scheduled banner) |
| **Set up recurring schedule** | "Create Schedule" | `schedule: { mode: "recurring", ... }` | `/schedules/{definitionId}` |

#### Recurring Schedule Panel Fields

When the user selects "Set up recurring schedule", the panel expands to show:

1. **Schedule name** — auto-filled from workflow title, editable
2. **Cron expression** — text input with inline validation
3. **Cron preview** — human-readable label (e.g., "Every day at 2:00 AM Pacific")
4. **Timezone** — dropdown of common IANA timezones + search
5. **Enabled** — toggle (default: on)
6. **Category** — proposed and optional; see [Categories](../UI/RecurringSchedulesPage.md#101-categories)

Advanced policy options (overlap, catchup, jitter) are deferred to the schedule detail page after creation to keep the submit form simple.

#### Natural-language conversion

This panel and the schedule editor both offer **Describe the schedule** with **Convert to cron** (Enter also converts). Conversion runs only on that action, never while typing or on Save, and it only fills the draft cron and timezone; the readable cadence shows the result and saving stays a separate decision. Text that already is a valid cron expression is accepted without inference.

`POST /api/executions/schedule-conversions` with `{requestId, text, timezone, profileId}` starts one ordinary workflow, or reattaches to it when the same Convert is resent after a lost reply. `GET /api/executions/{workflowId}/schedule-conversion` returns `pending`, the validated answer (`ok` with `cron` and `timezone`, `needs_clarification` with a question, `unsupported` with a reason), or `failed`/`unavailable` with a message, plus the effective profile, model, elapsed time and usage when recorded. A readable run that is not a conversion gets 404 `schedule_conversion_not_found`, unlike a run the caller cannot read. While it waits, the form shows the run's state and waiting reason (such as a capacity wait) and links the run; it ignores a result that arrives after the text, timezone or profile changed, and cancels the run through the ordinary cancel route once the returned deadline passes, even when a result read stalls. It calls the run canceled only when that route confirms it; otherwise it says the run may still be running. A failed conversion leaves the draft untouched.

The run uses the form's Provider Profile, else the configured default, else the default Claude Code profile, and that profile's Haiku or Luna tier at low effort, validated before launch; it never falls back to a larger model or another profile. It has one agent step with a scratch workspace, publish mode `none`, no Skills, repository or review, a flat 300-second budget, and one attempt (`singleAgentAttempt`). The session launches with `toolAccess: none`, which only the Claude harness can enforce, so Codex and OpenCode profiles report the helper unavailable. Omnigent steps have no per-launch output-token cap; low effort, the budget and the bounded answer limit the cost instead.

The answer must be one JSON object of at most 2 KiB, saved through the ordinary report output. It is checked with the cron and timezone validators schedule creation uses: five numeric fields, Sunday as 0 or 7, day-of-month and day-of-week matched with OR, an IANA timezone, and at least one future run. A fixed UTC offset that replaces the selected timezone, or an approximation of something cron cannot express exactly, is never accepted.

#### Deferred One-Time Panel Fields

When the user selects "Schedule for later", the panel shows:

1. **Date picker** — calendar date
2. **Time picker** — hour and minute
3. **Timezone** — dropdown (defaults to browser timezone)
4. Combined values produce the `scheduledFor` ISO 8601 timestamp sent to the API.

> [!TIP]
> The timezone picker should default to the user's browser-detected timezone for the deferred one-time case, and to UTC for recurring schedules (matching existing behavior).

---

## 6. Scheduled Executions in Visibility and the Dashboard

### 6.1 How deferred one-time executions appear

When a workflow is started with `start_delay`:

- it is immediately visible in Temporal Visibility with `mm_state=scheduled`
- The dashboard shows it in the workflow list with `dashboardStatus=queued`
- until it starts, the proposed [Schedules page](../UI/RecurringSchedulesPage.md#15-one-time-runs-that-have-not-started) lists it too
- the detail page shows `state=scheduled` and a "Scheduled to run at {time}" indicator
- the execution transitions to `initializing` when the delay elapses

### 6.2 How recurring schedule runs appear

Each time a Temporal Schedule fires:

- a new workflow execution is created with a fresh `workflowId`
- `taskId == workflowId` for the newly created execution
- the execution reports `mm_state=scheduled` for a moment, or for as long as it is paused, then `initializing`
- Schedule detail pages show the run history, linking each run to its workflow detail page

### 6.3 Schedule list and detail routes

| Route | Purpose |
| --- | --- |
| `/schedules` | List recurring schedules |
| `/schedules/:scheduleId` | Schedule detail and run history |

---

## 7. Legacy Scheduling Compatibility

> [!NOTE]
> This section documents legacy scheduling infrastructure that may still exist in the codebase. It is not the canonical path for new scheduling work.

### 7.1 `RecurringWorkflowDefinition` / `RecurringWorkflowRun`

If `RecurringWorkflowDefinition` and `RecurringWorkflowRun` still exist in the codebase, they represent the earlier Postgres-backed scheduling infrastructure. This system was designed before Temporal Schedules became the canonical recurring mechanism.

Rules:

- new recurring scheduling work should use Temporal Schedules, not the Postgres-backed scheduler
- existing legacy schedules may continue to operate during migration
- the Postgres-backed scheduler should not be treated as the authoritative scheduling mechanism for Temporal-managed workflows

### 7.2 Queue-oriented target kinds

Legacy target kinds such as `queue_task`, `queue_task_template`, and `manifest_run` were designed for the earlier dispatch model. For Temporal-managed recurring work, the schedule target should reference a Temporal workflow type and start parameters, not queue-dispatch objects.

---

## 8. Cron Expression Reference

The cron field uses standard 5-field POSIX cron syntax:

```
┌───────── minute (0–59)
│ ┌────── hour (0–23)
│ │ ┌─── day of month (1–31)
│ │ │ ┌ month (1–12)
│ │ │ │ ┌ day of week (0–7, where 0 and 7 = Sunday)
│ │ │ │ │
* * * * *
```

**Common examples:**

| Expression | Meaning |
| --- | --- |
| `0 2 * * *` | Every day at 2:00 AM |
| `*/15 * * * *` | Every 15 minutes |
| `0 9 * * 1-5` | Weekdays at 9:00 AM |
| `0 0 1 * *` | First of every month at midnight |
| `30 18 * * 5` | Every Friday at 6:30 PM |

> [!TIP]
> All cron times are interpreted in the schedule's configured `timezone`. When creating schedules via the API, ensure the timezone is a valid IANA name (e.g., `America/New_York`, `Europe/London`, `UTC`).

---

## 9. API Quick Reference

### Start a workflow immediately

```bash
curl -X POST http://localhost:7000/api/executions \
 -H "Content-Type: application/json" \
 -H "Authorization: Bearer $TOKEN" \
 -d '{
 "workflowType": "MoonMind.UserWorkflow",
 "title": "Fix login bug",
 "initialParameters": {
 "runtime": "claude_code",
 "model": "gemini-2.5-pro",
 "repository": "MoonLadderStudios/MoonMind"
 }
 }'
```

### Start a deferred one-time workflow

```bash
curl -X POST http://localhost:7000/api/executions \
 -H "Content-Type: application/json" \
 -H "Authorization: Bearer $TOKEN" \
 -d '{
 "workflowType": "MoonMind.UserWorkflow",
 "title": "Deploy staging environment",
 "initialParameters": {
 "runtime": "claude_code",
 "model": "gemini-2.5-pro",
 "repository": "MoonLadderStudios/MoonMind"
 },
 "schedule": {
 "mode": "once",
 "scheduledFor": "2026-03-19T02:00:00Z"
 }
 }'
```

### Create a recurring schedule

```bash
curl -X POST http://localhost:7000/api/recurring-workflows \
 -H "Content-Type: application/json" \
 -H "Authorization: Bearer $TOKEN" \
 -d '{
 "name": "Daily code review",
 "cron": "0 2 * * *",
 "timezone": "America/Los_Angeles",
 "scopeType": "personal",
 "workflowType": "MoonMind.UserWorkflow",
 "initialParameters": {
 "runtime": "claude_code",
 "model": "gemini-2.5-pro",
 "repository": "MoonLadderStudios/MoonMind"
 }
 }'
```

### Trigger manual run

```bash
curl -X POST http://localhost:7000/api/recurring-workflows/$SCHEDULE_ID/run \
 -H "Authorization: Bearer $TOKEN"
```

### List run history

```bash
curl http://localhost:7000/api/recurring-workflows/$SCHEDULE_ID/runs?limit=50 \
 -H "Authorization: Bearer $TOKEN"
```

---

## 10. Runtime Config for Dashboard

The dashboard's schedule UI is powered by the `sources.schedules` block in the runtime config (built by `build_runtime_config()` in `workflow_console_view_model.py`):

```json
{
 "sources": {
 "schedules": {
 "list": "/api/recurring-workflows?scope=personal",
 "create": "/api/recurring-workflows",
 "detail": "/api/recurring-workflows/{id}",
 "update": "/api/recurring-workflows/{id}",
 "runNow": "/api/recurring-workflows/{id}/run",
 "runs": "/api/recurring-workflows/{id}/runs?limit=200"
 }
 }
}
```

---

## 11. Troubleshooting

### Schedule is enabled but no runs appear

1. Verify the cron expression is valid and the next scheduled time is resolvable.
2. Check that the Temporal Schedule is active (use `temporal schedule describe`).
3. Confirm the overlap policy is not skipping runs due to a still-active previous execution.

### Deferred one-time workflow is not starting

1. Verify that `scheduledFor` was in the future when the workflow was created.
2. Check that the workflow exists in Temporal Visibility with `mm_state=scheduled`.
3. Confirm the workflow worker fleet is running and polling the `mm.workflow` queue.

### Timezone mismatches

All `scheduledFor` and `next_run_at` values are stored in UTC. Cron expressions are evaluated in the schedule's configured timezone. Verify the `timezone` field is a valid IANA timezone name, not an offset like `GMT-7`.
