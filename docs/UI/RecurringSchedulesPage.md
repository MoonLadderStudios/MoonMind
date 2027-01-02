# Schedules Page

Owners: MoonMind Engineering
Canonical for: the Schedules dashboard page, its recurring schedule table and sidebar, its group of one-time runs that have not started, schedule detail workspace composition, and shell/workspace list display behavior for schedules

The page name, the one-time group, and categories are proposed. The running dashboard calls this page Recurring and shows the latest finished run alongside optional setup columns.

---

## 1. Purpose

Schedules answers two questions: what is set to run later, and how did each schedule's last run turn out? It lists recurring schedules, and above them any one-time runs that have not started yet.

The page helps operators scan, create, inspect, edit, pause, resume, manually run, and delete recurring workflow schedules. It should reuse the Workflows list/detail mental model: a full table for scanning many items, a sidebar for adjacent navigation after selecting an item, and a detail page for controlling the selected entity.

This page is not a generic Temporal namespace browser or a second Workflows list. It controls recurring schedule definitions; a one-time run is an ordinary workflow that appears here only until it starts.

---

## 2. Related docs and implementation surfaces

Use this document for Schedules page behavior. Related docs:

- `docs/UI/CollectionWorkspaceLayout.md` — canonical dashboard navigation, shared collection-sidebar primitive, and the workflow and schedule detail frame.
- `docs/UI/WorkflowsListPage.md` — reference for the full Workflows table visual rhythm, filtering posture, loading states, mobile cards, pagination, and row scanning behavior.
- `docs/UI/WorkflowListDisplayModes.md` — reference for the shell/workspace list display radio group, the three-mode list model, and sidebar-as-table-slice visual contract.
- `docs/UI/WorkflowWorkspaceSidebar.md` — reference for desktop list-to-detail workspace composition and route-owned sidebars.
- `docs/UI/RecurringScheduleDetailsPage.md` — schedule detail data contract, edit, delete, run history, and detail error states; this document covers the full Schedules workspace around it.
- `docs/UI/WorkflowConsoleArchitecture.md` — dashboard route model and API boundary expectations.
- `docs/UI/DashboardDesignSystem.md` — shared dashboard visual language, focus states, density, panels, and motion posture.
- `docs/Temporal/WorkflowSchedulingGuide.md` — scheduling flows and backend/API expectations.
- `docs/Temporal/TemporalScheduling.md` — Temporal-native scheduling desired state.

Representative implementation surfaces:

```text
frontend/src/entrypoints/schedules.tsx
frontend/src/lib/collectionListDisplayMode.ts
frontend/src/components/CollectionSidebar.tsx
frontend/src/styles/dashboard.css
api_service/api/routers/recurring_workflows.py
api_service/services/recurring_workflows_service.py
```

---

## 3. Product stance

The page is named **Schedules**: a plain noun that matches its `/schedules` route and covers both kinds of entry.

1. A recurring schedule is a reusable definition that can spawn many workflow executions. Pause, resume, run now, edit, and delete act on the definition.
2. A one-time run is a single workflow execution with a future start time. It uses the normal workflow lifecycle, status, logs, artifacts, and detail page.
3. The two kinds stay in separate groups, never one table, because a definition and an execution have different states and actions.
4. The word "recurring" appears only where it tells the two kinds apart.

| Surface | Label |
| --- | --- |
| Navigation item, page title, sidebar heading | `Schedules` |
| One-time group | `One-time runs` |
| Table accessible name | `Recurring schedules` |
| Sidebar accessible name | `Schedule navigation` (distinct from workflow navigation) |
| Detail breadcrumb | `Schedules / {schedule name}` |

---

## 4. Route and hosting model

| Route | Purpose |
| --- | --- |
| `/schedules` | One-time runs that have not started, then the full recurring schedule table. |
| `/schedules/{definitionId}` | Recurring schedule detail, controls, configuration, and run history. |

Rules:

1. `/schedules` opens in full table mode on desktop.
2. `/schedules/{definitionId}` opens in schedule detail mode with the schedule sidebar visible by default on desktop.
3. `definitionId` is the stable MoonMind product identity for the schedule definition, never a spawned workflow execution ID.
4. Internal navigation uses the dashboard SPA/router model where available, not document reloads.
5. Direct deep links to either route remain reloadable and shareable.
6. The browser calls MoonMind APIs only. It must not call Temporal directly.

---

## 5. List display mode model

Schedules participates in the shared `hidden`/`sidebar`/`table` list display system (`frontend/src/lib/collectionListDisplayMode.ts`), but the entity is a recurring schedule definition rather than a workflow execution. Its mode and selection state, persisted as `recurringListDisplayMode` and `lastSelectedDefinitionId` in dashboard preferences, are independent of Workflow state. Those stored names stay as they are, so the page's rename keeps saved choices.

| Current route family | Selected mode | Required route result | Primary surface | List surface |
| --- | --- | --- | --- | --- |
| `/schedules` | `table` | Stay on `/schedules`. | Full schedule table. | Table. |
| `/schedules` | `sidebar` | Navigate to the last selected recurring schedule when the table shows it, otherwise the first visible one. | Schedule detail. | Sidebar. |
| `/schedules` | `hidden` | Same selection as `sidebar`. | Schedule detail. | None. |
| `/schedules/{definitionId}` | `table` | Navigate to `/schedules`. | Full schedule table. | Table. |
| `/schedules/{definitionId}` | `sidebar` | Stay on current detail route. | Schedule detail. | Sidebar. |
| `/schedules/{definitionId}` | `hidden` | Stay on current detail route. | Schedule detail. | None. |

Default behavior:

1. Direct desktop visits to `/schedules` resolve to `table` mode regardless of persisted preference.
2. Direct desktop visits to `/schedules/{definitionId}` resolve to the persisted `hidden` or `sidebar` mode, otherwise `sidebar`.
3. Switching to `table` from detail unmounts the detail pane and returns to the full table.
4. Switching to `sidebar` or `hidden` from the table requires a selected schedule: route selection, then the remembered selection if the filtered, sorted table shows it, then the first visible row. A remembered ID the table does not show is dropped silently.
5. If no recurring schedule is selectable, stay on `/schedules`, keep the empty table state visible, and announce that there is no recurring schedule to open.
6. Mode never appears in the detail path; detail URLs remain canonical.
7. Mobile does not expose desktop-only sidebar behavior.

---

## 6. Shell/workspace list display radio control

The list display selector belongs to the Schedules collection's shell/workspace utility region. It remains adjacent to route and collection context without becoming a centered masthead element or moving into page content, the sidebar, or the table toolbar. Radio semantics, keyboard behavior, and visual treatment are shared with Workflows; see `docs/UI/WorkflowListDisplayModes.md`.

| Mode | Icon | Accessible label |
| --- | --- | --- |
| `hidden` | `Square` | `No list` |
| `sidebar` | `PanelLeft` | `Sidebar list` |
| `table` | `Rows3` | `Full table` |

Rules:

1. On Schedules routes, the group's accessible name is `Schedules list display`.
2. The selected option reflects the resolved mode after route transitions settle.
3. `table` always means the full table at `/schedules`.
4. `sidebar` always means the schedule sidebar beside schedule detail.
5. `hidden` keeps the current detail route and removes only the schedule sidebar.
6. Schedule detail must never show Workflow rows as its list region.
7. Routes without declared Schedules list-display behavior hide the control.
8. Mobile omits desktop-only modes.

---

## 7. Default full-table page layout

The `/schedules` table starts directly below the masthead, or below the one-time group when a run is waiting (section 15), and reaches both page edges. It uses the Workflows table's header, divider, and transparent body treatment, without a title/description band, refresh/add toolbar, summary counts, or standalone Filters button. An accessible page heading and browser-tab title remain available.

Creation stays available through a compact `+` action in the shell on the overview and beside the sidebar heading on desktop detail. Both use the accessible label `Create recurring schedule` and open `/workflows/new?scheduleMode=recurring`.

Selecting a schedule name opens `/schedules/{definitionId}`. Table mode does not mount a detail pane.

---

## 8. Saved runtime metadata

Provider Profile, repository, model, and effort describe the saved target, rather than a past occurrence. Current Temporal targets store parameters in `initialParameters`; older queue targets use `job.payload`. Structured repository references display their repository name. A saved model tier displays as `Tier N`; missing values display `-` instead of implying a resolved model or profile. Dispatch and policy diagnostics remain on detail.

---

## 9. Full table row model and columns

The recurring schedule table should feel like a schedule-specific sibling of the Workflows table. Rows are schedule definitions from the list API; their fields are listed in the data contract of `docs/UI/RecurringScheduleDetailsPage.md`.

Desktop table columns:

| Column | Contents |
| --- | --- |
| Schedule | Schedule name linked to detail; column filter. |
| State | Active, Paused, Waiting for provider, or Needs attention; column filter. |
| Cadence / Timezone | Human-readable cadence with raw cron tooltip; column filter. |
| Next run | Next occurrence time; server sorting. |
| Last result | How the newest finished run ended, and when, linked to that run; `-` until one finishes. Future review integration: each set the run submitted for [review](./ReviewPage.md) adds a link, such as `Review 4 images`, which names the decision once there is one. |
| Provider Profile (optional) | Saved target's Provider Profile reference; column filter and server sorting. |
| Repository (optional) | Saved repository name; column filter. |
| Model (optional) | Saved admitted model, falling back to authored runtime model or tier. |
| Effort (optional) | Saved admitted effort, falling back to authored runtime effort. |
| Actions | Run now and pause/resume when available. |

Rules:

1. The first column is the primary accessible link to `/schedules/{definitionId}`; row click may be supported, but the schedule name remains a normal link.
2. Columns lead with what the schedule is, whether it is active, when it runs, and how it last went. Optional columns are off by default. **View options** in the Actions header turns them on, as in Workflows, and remembers the choice.
3. The `State` column uses the dashboard status pill style family; `Needs attention` is visually distinct without relying on color alone.
4. State says whether the schedule can start runs; Last result says what a run achieved, with the same status pill as Workflows. Starting a run is not a result, so a skipped, deferred, or failed dispatch never fills the column; State flags the last two, and detail explains them. While a newer run is going, the cell also says `Running`.
5. Provider Profile, repository, model, and effort use separate columns. The API resolves each schedule's `providerProfile`, so the column shows exactly what its filter and sort use. It prefers the admitted snapshot reference or top-level provider identity, and never reports an agent-profile identity as a Provider Profile.
6. Raw target payload belongs in detail, not the table.
7. The table uses the same density, header, border, hover, focus, loading, empty, and error visual language as Workflows.
8. The empty state explains that schedules can be created from the workflow page; the shell retains its create action.
9. Last results arrive with the list response, read for the whole page at once. The table must not fetch runs one by one or show spawned workflow steps, logs, artifacts, or diagnostics.

---

## 10. Filters, sorting, pagination, and URL state

Filter fields are Schedule, State, Provider Profile, Target, Repository, Cadence / Timezone, Next run, Last scheduled, Dispatch, and Updated (`RECURRING_FILTER_LABELS` in `schedules.tsx`).

Rules:

1. Filter controls belong to columns where possible; Schedule, State, Provider Profile, Repository, and Cadence / Timezone have desktop column filters.
2. There is no standalone desktop Filters button. On the mobile card layout, an icon-only filter entry, with View options beside it, opens the filter sheet even before a filter is applied. Existing active chips can also reopen their filter sheet, including filters retained in older URLs.
3. Active filter chips summarize applied filters, including those on hidden columns, and reopen the corresponding filter section.
4. Filter and page-size changes reset pagination to the first page.
5. Filtering, sorting, and cursor pagination are server-authoritative, so the table can present them as ordering across the full result set.
6. URL query parameters preserve filters, page size, cursor, sort, and safe return context.
7. URL state must not include raw target payloads, prompts, secrets, logs, artifacts, or large detail data.

### 10.1 Categories

A schedule can have one **Category**: a short name for the kind of work, such as `Game art` or `Marketing`. There is one rather than several, so every schedule belongs to exactly one group. Create and the schedule editor have the same optional field, where people type a new name or pick one already in use. Matching ignores case and outer spaces, so a category never appears twice.

1. **View options** switches the table between **All schedules** and **By category** and remembers the choice. The switch appears once any schedule has a category.
2. By category shows each category with its name and count, in alphabetical order. Groups can be closed, and stay closed on the next visit. Schedules without a category come last, under **No category**, so none goes missing.
3. The server does the grouping, as it does the sorting, so a count covers the whole group and a closed group takes no room on the page.
4. MoonMind suggests no categories and keeps no list of them to manage: a category exists while a schedule uses it. It never affects permissions, credentials, or how a run executes.

---

## 11. Schedule sidebar

When a user opens `/schedules/{definitionId}` on desktop, the workspace shows a schedule sidebar by default.

The sidebar is the collapsed table-slice version of the recurring schedule table. It is not a generic nav menu and not the Workflows sidebar. One-time runs are not in it, because they open in Workflows.

```text
┌──────────────────────────────┐
│ Schedules                [+] │
├──────────────────────────────┤
│ Nightly code scan       ▶    │
├──────────────────────────────┤
│ Weekly dependency audit  Ⅱ   │
└──────────────────────────────┘
```

Rules:

1. The sidebar uses the shared `CollectionSidebar` shell, header, row metrics, selected/focus states, divider, scrolling, and localized state components, so it reads as the first-column slice of the full table rather than cards, a menu, or a separate navigation rail.
2. It is the first content-region column and is never wrapped inside the detail frame or a centered page container.
3. Sidebar rows link to `/schedules/{definitionId}`; the active row exposes `aria-current="page"`.
4. The sidebar reuses the table's list query and cached data, including its category groups.
5. Sidebar failures do not block selected detail from rendering, and detail failures do not erase a loaded sidebar.
6. The sidebar header row remains visible during loading, empty, and error states.
7. Rows show an accessible Active or Paused icon, without next-run text; dispatch attention remains in detail and the full table State.
8. Rows must not grow individually based on long descriptions, errors, payloads, or target metadata. Long names clamp; full names remain available through accessible text or title attributes when appropriate.
9. The sidebar has no search box or refresh action. Its localized error state retains Retry.
10. A compact `+` action sits to the right of the heading, using the same primary-button treatment as Skills.
11. Clicking a spawned Workflow run inside detail navigates to the Workflow detail route and does not change the sidebar selection.

---

## 12. Detail page composition

The schedule detail page is a schedule-definition control surface. It uses the shared `EntityDetailFrame` and the Workflow detail composition without implying the schedule definition is itself a workflow execution. Edit, delete, run history, and detail error behavior are defined in `docs/UI/RecurringScheduleDetailsPage.md`.

```text
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ Masthead navigation                                                                    │
├──────────────────────────┬─────────────────────────────────────────────────────────────┤
│ Schedule sidebar         │ Shared entity-detail frame                                  │
│ content-region far-left  │ breadcrumb, title/state/actions                            │
│                          │ summary/facts, tabs, main, optional rail                   │
└──────────────────────────┴─────────────────────────────────────────────────────────────┘
```

The schedule sidebar and detail frame are workspace siblings. The full composition is fluid and must not be centered inside a narrower page container.

Header content:

| Element | Contract |
| --- | --- |
| Breadcrumb | `Schedules / {schedule name}`. |
| Title | schedule name. |
| Subtitle | description or compact target summary. |
| State pill | Active, Paused, Waiting for provider, Needs attention. |
| Primary actions | Refresh, Edit schedule, Run now, Pause/Resume. |
| Destructive action | Delete schedule when backend config exposes delete and authorization allows it. |

Summary cards:

| Card | Source |
| --- | --- |
| Next run | `nextRunAt`. |
| Cadence | Human-readable cadence plus `timezone`; raw `cron` stays in the editor and the Details disclosure. |
| Last run | `lastScheduledFor`. |
| Dispatch | `lastDispatchStatus`; `lastDispatchError` appears in the Details facts. |

Main sections:

| Section | Purpose |
| --- | --- |
| `Overview` | High-level state, target, next run, cadence, timezone, policy, latest dispatch. |
| `Runs` | Schedule-owned run history; spawned workflows link to Workflow detail. |
| `Configuration` | Read-only configuration by default; edit mode when editing. |
| `Target payload` | Advanced/debug payload in a closed disclosure. Definition and Temporal schedule IDs, scope, and raw cron sit in a closed Details disclosure; overlap and catch-up policy stay visible. |

Rules:

1. Workflow steps, artifacts, logs, and execution diagnostics stay on Workflow detail, which remains the source of truth for execution-specific state. Runs link to `/workflows/{workflowId}?source=temporal` when workflow IDs are available.
2. Editing and Run Now stay on `/schedules/{definitionId}`; a successful edit refetches detail and run history, and Run Now refreshes run history. Pause/Resume is available from detail when authorized.

---

## 13. Schedule actions

These actions operate on the recurring schedule definition unless explicitly stated otherwise. A waiting one-time run has its own action (section 15).

| Action | Surface | Behavior |
| --- | --- | --- |
| Create | Shell or sidebar heading | Starts recurring schedule creation at `/workflows/new?scheduleMode=recurring`. |
| Open detail | Table row or sidebar row | Navigates to `/schedules/{definitionId}`. |
| Edit schedule | Detail | Edits definition fields such as name, description, category, enabled, cron, timezone, policy, and supported target parameters. |
| Run now | Table row or detail | Creates an immediate manual run from the definition. |
| Pause / Resume | Table row or detail | Disables or re-enables future automatic dispatch without deleting prior runs. |
| Delete schedule | Detail | Stops future recurring runs by deleting or disabling the definition and Temporal schedule. |
| Open spawned workflow | Run history row | Navigates to normal Workflow detail. |

Rules:

1. Row actions in the full table are limited to safe, common actions unless the action menu has clear confirmation and permission handling.
2. Destructive deletion belongs on detail, visually separated from routine actions.
3. Permission-disabled actions expose useful disabled reasons when the backend provides them.
4. Delete is rendered only when runtime config exposes a delete route and authorization allows it.
5. Schedule deletion must not delete workflow executions the schedule spawned.

---

## 14. API and runtime config expectations

The page uses MoonMind recurring schedule APIs. The router owns instance-wide
visibility and action permissions; the dashboard consumes those decisions.
It admits requests through `get_instance_access`. Stored
`ownerUserId`, `scopeType`, and `scopeRef` are legacy provenance, not human
ownership gates. The deprecated `scope=personal` and `scope=global` query values
are accepted but ignored; new requests omit them. The dashboard also removes
`scope` from retained boot-config URLs.

Current runtime config from `api_service/api/routers/workflow_console_view_model.py`:

```json
{
  "sources": {
    "schedules": {
      "list": "/api/recurring-workflows",
      "create": "/api/recurring-workflows",
      "detail": "/api/recurring-workflows/{definitionId}",
      "update": "/api/recurring-workflows/{definitionId}",
      "runNow": "/api/recurring-workflows/{definitionId}/run",
      "runs": "/api/recurring-workflows/{definitionId}/runs?limit=200",
      "delete": "/api/recurring-workflows/{definitionId}"
    }
  }
}
```

Endpoint purposes:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/recurring-workflows` | Load the instance schedule list after admission. |
| `GET` | `/api/recurring-workflows/{definitionId}` | Load schedule detail. |
| `PATCH` | `/api/recurring-workflows/{definitionId}` | Save schedule edits. |
| `POST` | `/api/recurring-workflows/{definitionId}/run` | Trigger immediate manual run. |
| `GET` | `/api/recurring-workflows/{definitionId}/runs` | Load schedule-owned run history. |
| `DELETE` | `/api/recurring-workflows/{definitionId}` | Delete or disable future recurring dispatch. |

Definition fields are listed in the data contract of `docs/UI/RecurringScheduleDetailsPage.md`.

The router returns result-level `count`, `activeCount`, `next24hCount`,
`attentionCount`, and action permissions. Every matching schedule is ordered,
with the ID breaking ties in the requested direction, before cursor paging, so
counts include off-page rows and do not change with the sort. The database
applies the Schedule and Cadence filters and, for `updatedAt`, `name`, `cron`
and `timezone` sorts, the code-point order, page and counts; other filters and
sorts read narrow rows, and only page rows load whole. Rows, filters, sort
keys, and counts read one schedule state: one Temporal listing per request, or
stored fields when Temporal cannot be read. A schedule the listing lacks is
described, at most eight at once, only for its row or the due and attention
counts, which need every enabled match. A next run Temporal reports as absent,
as for a paused or missing schedule, stays absent instead of reviving the
stored time.
The admitted operator can manage every instance schedule; the UI
must use the returned action fields and disabled reasons rather than infer
permissions from scope or owner fields. Delete additionally requires the
runtime-config route. Rows carry nested `target` metadata rather than a compact
target summary. The list returns `lastResult` from a single bounded execution lookup for the page; the proposed `category` is not yet implemented. A result lookup failure marks its column unavailable without hiding schedules.

---

## 15. One-time runs that have not started

Create can start a workflow once, at a set time or after a delay. Until it starts, that run appears in a **One-time runs** group above the recurring schedule table, soonest first:

```text
One-time runs
  Draft release notes      Tomorrow, 9:00 AM      Cancel

Recurring schedules
  Nightly code scan        Active                 ...
```

Rules:

1. The group appears only when a run is waiting. With none, the page shows the recurring table alone, without a heading for either kind.
2. Each row shows the workflow's name and start time, with **Cancel**. The name opens the normal Workflow detail page.
3. A run leaves the group when it starts or is canceled. A paused run has not started, so it stays and is marked paused. Workflows lists the run the whole time.
4. Cancel asks for confirmation, then uses the workflow's own cancel action and permission.
5. The group has no way to change a start time, because [no endpoint changes it](../Temporal/TemporalScheduling.md#63-api-contract). To move a run, cancel it and create it again.
6. A run that a recurring schedule started never appears in the group or gets its Cancel action, even when it was due at the same time as a one-time run.

The group needs no new storage, but the server must tell the two kinds apart. A recurring run also holds the `scheduled` state, for a moment or for as long as it is paused, so `stateIn=scheduled` alone would list it here, and list rows do not say where a run came from. The executions list therefore needs a filter by origin. Temporal already records it: a run that a schedule started, including by Run now, carries `TemporalScheduledById`, which its visibility store can filter on.

The group loads separately from the recurring schedules, so neither can hide the other when it fails, and the table's filters, counts, and paging cover recurring schedules only. The page orders these runs itself after reading all of them, because Temporal's SQL visibility store rejects `ORDER BY`.

---

## 16. Empty, loading, error, and permission states

Full table states:

| State | Behavior |
| --- | --- |
| One-time runs unavailable | Say so in one line with Retry above the table; while loading or with none waiting, show nothing. |
| Last results unavailable | Show `Unavailable` in the column and keep the rest of each row. |
| Loading | Preserve the table header and show table skeletons. |
| Empty | Show `No recurring schedules yet. Create one from the workflow page.`; the shell keeps its create action. |
| Filtered empty | Show `No recurring schedules match the current filters.` and keep filters editable. |
| List error | Show a recoverable error in the table region; keep the shell/workspace mode selector available. |
| Permission denied | Show an access message without leaking schedule identities. |

Sidebar states:

| State | Behavior |
| --- | --- |
| Loading | Preserve header row and divider; show `Loading recurring schedules...`. |
| Empty | Preserve sidebar frame and show `No recurring schedules yet.` |
| Error | Show `Schedule navigation is unavailable.` with Retry; do not block selected detail. |
| Selected item absent from list | Keep the detail route authoritative and show a pinned `Current recurring schedule` row. |

Detail states follow `docs/UI/RecurringScheduleDetailsPage.md`: loading appears beside the sidebar when it is available, and a detail error does not erase a loaded sidebar.

---

## 17. Responsive behavior

Desktop:

1. `/schedules` renders full table mode; `/schedules/{definitionId}` renders sidebar plus detail by default.
2. The shell/workspace list display radio control is available on Schedules routes.
3. Sidebar and detail scroll independently when practical.

Tablet / narrow desktop:

1. The table may reduce visible columns or use column visibility controls.
2. The sidebar may collapse at a breakpoint where detail becomes too narrow; a sidebar hidden by layout must not leave active desktop sidebar controls in the accessibility tree.

Mobile:

1. Use a card-list-to-standalone-detail flow without the desktop list display control or sidebar.
2. Creation remains available in shell navigation.
3. Cards include schedule name, state, cadence, next run, last result, and any optional columns turned on. One-time runs are cards above them.
4. Mobile detail keeps the same actions and run-history behavior.

---

## 18. Accessibility requirements

Mode-control and sidebar rules above and in `docs/UI/WorkflowListDisplayModes.md` apply. In addition:

1. Route-changing mode switches restore focus deterministically to the page title, selected schedule row, active sidebar row, or detail heading.
2. The full table is named `Recurring schedules`, the one-time group `One-time runs`, and the sidebar `Schedule navigation`; the sidebar header row is not announced as a selectable schedule.
3. The create button has the accessible label `Create recurring schedule`.
4. Status and attention are not conveyed by color alone.
5. Error and permission messages use appropriate live-region or alert semantics when they appear after user action.
6. Icon-only controls have accessible names and visible focus states.
7. Long schedule names and IDs remain accessible even when visually truncated.

---

## 19. Motion and continuity

Switching between full table and sidebar/detail should feel like changing how much of the same recurring schedule list is visible, following the motion rules in `docs/UI/WorkflowListDisplayModes.md`: no large page-slide animations, stable header and row heights between table and sidebar, preserved shell continuity, selected schedule identity, list query context, and scroll position (or selected row and focus target when scroll cannot be kept), and near-instant changes in reduced-motion mode.

---

## 20. Testing contract

Implementation should add or preserve tests for these behaviors:

1. The navigation item and page title are `Schedules`.
2. `/schedules` resolves to full table mode on desktop, starting at the top without an overview control band or schedule counts.
3. The create action has accessible text `Create recurring schedule` and points to the recurring creation flow.
4. The shell/workspace utility region renders the `Schedules list display` radio group on Schedules routes with `No list`, `Sidebar list`, and `Full table` options.
5. Selecting `Full table` from detail navigates to `/schedules` and unmounts the detail pane.
6. Selecting `Sidebar list` from `/schedules` opens the last selected recurring schedule when the filtered table shows it, otherwise the table's first visible schedule.
7. Selecting `No list` on detail keeps the detail route and hides the schedule sidebar.
8. Selecting a schedule from the table navigates to `/schedules/{definitionId}`.
9. Direct desktop visits to `/schedules/{definitionId}` render the schedule sidebar by default; it lists recurring schedules, not workflows, and the active row exposes `aria-current="page"`.
10. Sidebar failure does not prevent authorized detail from rendering, and detail failure does not erase a loaded sidebar.
11. A waiting one-time run appears in its own group, never in the recurring table or sidebar, stays while paused, and leaves when it starts or is canceled. A recurring run due at the same time never appears there. With none waiting, the group is not rendered.
12. Run-history rows link to Workflow detail when spawned workflow IDs are available.
13. Delete confirmation copy says prior workflow executions and artifacts remain available.
14. Mobile does not expose non-rendered desktop sidebar controls.
15. Keyboard users can operate the radio group and receive deterministic focus after navigation; reduced-motion settings avoid large layout animations.
16. Unauthorized schedules never appear in table rows, sidebar rows, first-row fallback, remembered selections, or pinned current rows.
17. A run that started and then failed shows as failed in Last result, and the list request alone fills the column.
18. By category shows every matching schedule exactly once, including those without a category, and the choice survives a reload.
