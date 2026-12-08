# Workflow Cancellation

Owners: MoonMind Engineering

## 1. Purpose

This document outlines **Workflow Cancellation** in MoonMind so that:

* Workflow Executions can be cancelled while **queued** (pending execution).
* Workflow Executions can be cancelled while **running natively as Temporal Workflows** (via Temporal Cancellation Requests).
* Cancellation is exposed through:
  * **MoonMind dashboard** (thin dashboard over REST)
  * **REST API endpoint(s)** (under `/api/executions`)
  * **MCP tool call** (under `/mcp/tools/call`)

---

## 2. Goals and Non-Goals

### Goals

1. **Queued cancellation**: user cancels a job → job transitions to `cancelled`.
2. **Running cancellation**: user requests cancellation for a running workflow → API sends a Temporal Cancellation Request, workflow detects request, stops execution gracefully, and job transitions to `cancelled`.
3. **Unified surfaces**: UI + REST + MCP all map to the **same API service methods**.
4. **Auditability**: cancellation actions are visible in workflow history and UI events.
5. **Resource lease cleanup**: cancellation must release shared resources (provider-profile slots) so they are not orphaned.

### Non-Goals

* "Hard kill" guarantees for external CLIs that do not respect SIGINT/SIGTERM. We will do best-effort termination of subprocess Sandbox activities.

---

## 3. Architecture

MoonMind Workflow runs are durably orchestrated by Temporal Workflows (e.g., `MoonMind.UserWorkflow`). The cancellation flow mirrors standard Temporal patterns.

* The MoonMind dashboard issues a cancel command to the Control Plane API (`POST /api/executions/{workflowId}/cancel`).
* If a Temporal Workflow Execution `MoonMind.UserWorkflow` is active, the API sends a standard **Temporal Cancellation Request** to the workflow via the Temporal Client.
* Legacy queue lifecycle routes are not an active cancellation surface.

### 3.1 Temporal Workflow Graceful Cancellation

* The `MoonMind.UserWorkflow` workflow receives the Cancellation Request where it is waiting. A running step's `MoonMind.AgentRun` child or Activity raises `ChildWorkflowError`/`ActivityError` with a `CancelledError` cause; a timer or wait raises `asyncio.CancelledError`. The run classifies both by cause, so the step is not recorded as failed and no later step starts, whatever the plan's failure mode.
* A running container-job step cancels its job. The run then finalizes as canceled once (finish summary, `mm_state=canceled`, terminal record) and re-raises, so Temporal closes it `CANCELED`.
* `MoonMind.AgentRun` handles either form by releasing its **provider-profile slot** and pool capacity and cancelling its launched runtime.
* The API/UI observes the `CANCELED` status via the Temporal Visibility index or Webhooks and mirrors the `cancelled` state to the user.

---

## 4. REST API Surface

### Request cancellation (user action)

`POST /api/executions/{workflowId}/cancel`

* Auth: `get_current_user()`
* Body: `{ "reason"?: string }`
* Behavior:
  * If a Temporal Workflow is running: Signal/Cancel the Temporal execution.
  * If the job is already terminal: idempotent no-op or 409 state conflict.

Response: execution status with `status: cancelled` or `status: cancelling` (if waiting for Temporal tear-down).

---

## 5. Worker Runtime Cancellation (Cooperative)

Temporal Activities executing long-running steps (e.g., calling an LLM or running a CLI via Sandbox) must heartbeat to the Temporal Server if they wish to receive cancellation mid-flight.

1. **LLM Activities**: The activity periodically heartbeats. If the workflow was cancelled, the heartbeat raises `ActivityCancelledError`. The activity catches this, cleans up, and terminates.
2. **Sandbox CLI Activities**: Long-running CLI calls executed via `asyncio.create_subprocess_exec` must pass a cancellation token or trap the `ActivityCancelledError`. On cancellation:
   * Send `SIGINT` (graceful).
   * After a short grace period, send `SIGKILL`.
   * Ensure the child process group is terminated cleanly to prevent orphaned Docker/OS processes.

---

## 6. Provider Profile Slot Cleanup on Cancellation

Managed agent runs (`MoonMind.AgentRun`) acquire provider profile slots from the `ProviderProfileManager` singleton workflow before launching. These slots are a limited resource (typically `max_parallel_runs: 1` per profile). The system must guarantee slot recovery regardless of how a workflow terminates.

### 6.1 Desired Behavior

* When a managed `AgentRun` workflow is cancelled (or times out, or fails), it **must** release its provider profile slot.
* The `ProviderProfileManager` must **not** rely solely on the child workflow's cleanup code to release slots. A defense-in-depth approach is required.
* Slot recovery must happen within a **reasonable bound** (minutes, not hours) to avoid blocking subsequent Workflow Execution submissions.

### 6.2 Defense-in-Depth Layers

The slot lifecycle is protected by multiple layers, ordered by reliability:

1. **Workflow-initiated release (primary)**: `MoonMind.AgentRun`'s `CancelledError`/`TimeoutError`/`Exception` handlers signal `release_slot` to the `ProviderProfileManager`. This is the fast path.
2. **Manager-side lease eviction (fallback guard)**: The `ProviderProfileManager` calls `evict_expired_leases()` every 60 seconds, removing leases older than `_MAX_LEASE_DURATION_SECONDS`. This catches cases where the workflow cleanup failed entirely.
3. **Manager-side active probing (recommended)**: The `ProviderProfileManager` should verify that lease-holding workflows are still running via Temporal visibility queries. Workflows in a terminal state that did not explicitly release get a capacity-consuming cleanup request — never an immediate release. A terminal workflow or a missing record is not proof that the exact runtime consumer stopped, so the slot stays spent until the designated cleanup owner confirms verified teardown.

### 6.3 Invariant

At steady state, every provider profile slot held by a lease must correspond to a **running** `MoonMind.AgentRun` workflow, or to a cleanup-requested lease whose consumer teardown is still being verified. A slot leased to a terminal workflow is reclaimed only through the verified-teardown handoff: request cleanup first, release only from positive teardown evidence.
