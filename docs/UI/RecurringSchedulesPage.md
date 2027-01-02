# Recurring Schedules Page

Owners: MoonMind Engineering
Canonical for: Recurring dashboard route, recurring schedule table, recurring schedule sidebar, schedule detail workspace composition, shell/workspace list display behavior for recurring schedules, and the product boundary between recurring schedules and one-off scheduled workflow executions

---

## 1. Purpose

MoonMind should expose recurring schedule definitions as a first-class dashboard workspace.

The page helps operators scan, create, inspect, edit, pause, resume, manually run, and delete recurring workflow schedules. It should reuse the Workflows list/detail mental model: a full table for scanning many items, a sidebar for adjacent navigation after selecting an item, and a detail page for controlling the selected entity.

This page is not a generic Temporal namespace browser and not a combined view of every future-dated workflow execution. It is the control-plane surface for reusable recurring schedule definitions.

---

## 2. Related docs and implementation surfaces

Use this document for Recurring schedules page behavior. Related docs:

- `docs/UI/CollectionWorkspaceLayout.md` — canonical masthead navigation, shared collection-sidebar primitive, and Workflow/Recurring detail frame.
- `docs/UI/WorkflowsListPage.md` — reference for the full Workflows table visual rhythm, filtering posture, loading states, mobile cards, pagination, and row scanning behavior.
- `docs/UI/WorkflowListDisplayModes.md` — reference for the shell/workspace list display radio group, the three-mode list model, and sidebar-as-table-slice visual contract.
- `docs/UI/WorkflowWorkspaceSidebar.md` — reference for desktop list-to-detail workspace composition and route-owned sidebars.
- `docs/UI/RecurringScheduleDetailsPage.md` — schedule detail data contract, edit, delete, run history, and detail error states; this document covers the full Recurring workspace around it.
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

The visible product surface is named **Recurring**, not broadly **Schedules**.

Core rules:

1. The navigation label is `Recurring`, a System menu destination under **Workflow resources** (see `docs/UI/CollectionWorkspaceLayout.md`).
2. The page title may be `Recurring` or `Recurring schedules`; use `Recurring schedules` where extra clarity is helpful.
3. The route remains `/schedules` for compatibility even though the visible label is `Recurring`.
4. The page lists recurring schedule definitions only.
5. One-off scheduled workflow executions belong in the Workflows table and Workflow detail pages.
6. A recurring schedule is a reusable definition that can spawn many workflow executions.
7. A one-off scheduled workflow is a single execution with a future scheduled time; it uses the normal workflow execution lifecycle, status, logs, artifacts, and detail surface.

Rationale:

- The API and detail model operate on recurring schedule definitions.
- The actions on this page, such as pause, resume, run now, edit cadence, and delete future dispatch, are definition-level actions.
- Mixing one-off scheduled executions into this table would blur execution state with schedule-definition state.
- Operators already inspect one-off workflow executions through Workflows, where scheduled timing, status, dependencies, artifacts, and logs are available.

Naming model:

| Surface | Label |
| --- | --- |
| Navigation item | `Recurring` |
| Page title | `Recurring schedules` |
| Table accessible name | `Recurring schedules` |
| Sidebar accessible name | `Recurring schedule navigation` (distinct from workflow navigation) |
| Detail breadcrumb | `Recurring / {schedule name}` |
| Route | `/schedules` |

---

## 4. Route and hosting model

| Route | Purpose |
| --- | --- |
| `/schedules` | Full Recurring table view. |
| `/schedules/{definitionId}` | Recurring schedule detail, controls, configuration, and run history. |

Rules:

1. `/schedules` opens in full table mode on desktop.
2. `/schedules/{definitionId}` opens in schedule detail mode with the recurring schedule sidebar visible by default on desktop.
3. `definitionId` is the stable MoonMind product identity for the schedule definition, never a spawned workflow execution ID.
4. Internal navigation uses the dashboard SPA/router model where available, not document reloads.
5. Direct deep links to either route remain reloadable and shareable.
6. The browser calls MoonMind APIs only. It must not call Temporal directly.

---

## 5. List display mode model

Recurring participates in the shared `hidden`/`sidebar`/`table` list display system (`frontend/src/lib/collectionListDisplayMode.ts`), but the entity is a recurring schedule definition rather than a workflow execution. Its mode and selection state, persisted as `recurringListDisplayMode` and `lastSelectedDefinitionId` in dashboard preferences, are independent of Workflow state.

| Current route family | Selected mode | Required route result | Primary surface | List surface |
| --- | --- | --- | --- | --- |
| `/schedules` | `table` | Stay on `/schedules`. | Full Recurring table. | Table. |
| `/schedules` | `sidebar` | Navigate to the last selected recurring schedule when the table shows it, otherwise the first visible one. | Recurring detail. | Sidebar. |
| `/schedules` | `hidden` | Same selection as `sidebar`. | Recurring detail. | None. |
| `/schedules/{definitionId}` | `table` | Navigate to `/schedules`. | Full Recurring table. | Table. |
| `/schedules/{definitionId}` | `sidebar` | Stay on current detail route. | Recurring detail. | Sidebar. |
| `/schedules/{definitionId}` | `hidden` | Stay on current detail route. | Recurring detail. | None. |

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

The list display selector belongs to the current Recurring collection's shell/workspace utility region. It remains adjacent to route and collection context without becoming a centered masthead element or moving into page content, the Recurring sidebar, or the table toolbar. Radio semantics, keyboard behavior, and visual treatment are shared with Workflows; see `docs/UI/WorkflowListDisplayModes.md`.

| Mode | Icon | Accessible label |
| --- | --- | --- |
| `hidden` | `Square` | `No list` |
| `sidebar` | `PanelLeft` | `Sidebar list` |
| `table` | `Rows3` | `Full table` |

Rules:

1. On Recurring routes, the group's accessible name is `Recurring list display`.
2. The selected option reflects the resolved mode after route transitions settle.
3. `table` always means the full Recurring table at `/schedules`.
4. `sidebar` always means a Recurring schedule sidebar beside Recurring schedule detail.
5. `hidden` keeps the current detail route and removes only the Recurring collection sidebar.
6. The Recurring detail page must never show Workflow rows as its list region.
7. Routes without declared Recurring list-display behavior hide the control.
8. Mobile omits desktop-only modes.

---

## 7. Default full-table page layout

The `/schedules` table starts directly below the masthead and reaches both page edges. It uses the Workflows table's header, divider, and transparent body treatment, without a title/description band, refresh/add toolbar, summary counts, or standalone Filters button. An accessible page heading and browser-tab title remain available.

Creation stays available through a compact `+` action in the shell on the overview and beside the Recurring sidebar heading on desktop detail. Both use the accessible label `Create recurring schedule` and open `/workflows/new?scheduleMode=recurring`.

The overview contains schedule definitions only; selecting a name opens `/schedules/{definitionId}`. Table mode does not mount a detail pane.

---

## 8. Saved runtime metadata

Provider Profile, repository, model, and effort describe the saved target, rather than a past occurrence. Current Temporal targets store parameters in `initialParameters`; older queue targets use `job.payload`. Structured repository references display their repository name. A saved model tier displays as `Tier N`; missing values display `-` instead of implying a resolved model or profile. Dispatch and policy diagnostics remain on detail.

---

## 9. Full table row model and columns

The Recurring table should feel like a schedule-specific sibling of the Workflows table. Rows are schedule definitions from the list API; their fields are listed in the data contract of `docs/UI/RecurringScheduleDetailsPage.md`.

Desktop table columns:

| Column | Contents |
| --- | --- |
| Schedule | Schedule name linked to detail; column filter. |
| State | Active, Paused, Waiting for provider, or Needs attention; column filter. |
| Provider Profile | Saved target's Provider Profile reference; column filter and server sorting. |
| Repository | Saved repository name; column filter. |
| Model | Saved admitted model, falling back to authored runtime model or tier. |
| Effort | Saved admitted effort, falling back to authored runtime effort. |
| Cadence / Timezone | Human-readable cadence with raw cron tooltip; column filter. |
| Next run | Next occurrence time; server sorting. |
| Actions | Run now and pause/resume when available. |

Rules:

1. The first column is the primary accessible link to `/schedules/{definitionId}`; row click may be supported, but the schedule name remains a normal link.
2. Column order keeps identity and state before saved runtime metadata and next timing.
3. The `State` column uses the dashboard status pill style family; `Needs attention` is visually distinct without relying on color alone.
4. Dispatch errors remain on detail, with overview attention indicated by State.
5. Provider Profile, repository, model, and effort use separate columns. The API resolves each schedule's `providerProfile`, so the column shows exactly what its filter and sort use. It prefers the admitted snapshot reference or top-level provider identity, and never reports an agent-profile identity as a Provider Profile.
6. Raw target payload belongs in detail, not the table.
7. The table uses the same density, header, border, hover, focus, loading, empty, and error visual language as Workflows.
8. The empty state explains that schedules can be created from the workflow page; the shell retains its create action.
9. The table must not fetch per-run workflow details or show spawned workflow steps, logs, artifacts, or diagnostics.

---

## 10. Filters, sorting, pagination, and URL state

Filter fields are Schedule, State, Provider Profile, Target, Repository, Cadence / Timezone, Next run, Last scheduled, Dispatch, and Updated (`RECURRING_FILTER_LABELS` in `schedules.tsx`).

Rules:

1. Filter controls belong to columns where possible; Schedule, State, Provider Profile, Repository, and Cadence / Timezone have desktop column filters.
2. There is no standalone desktop Filters button. On the mobile card layout, an icon-only filter entry opens the filter sheet even before a filter is applied. Existing active chips can also reopen their filter sheet, including filters retained in older URLs.
3. Active filter chips summarize applied filters and reopen the corresponding filter section.
4. Filter and page-size changes reset pagination to the first page.
5. Filtering, sorting, and cursor pagination are server-authoritative, so the table can present them as ordering across the full result set.
6. URL query parameters preserve filters, page size, cursor, sort, and safe return context.
7. URL state must not include raw target payloads, prompts, secrets, logs, artifacts, or large detail data.

---

## 11. Recurring schedule sidebar

When a user opens `/schedules/{definitionId}` on desktop, the workspace shows a recurring schedule sidebar by default.

The sidebar is the collapsed table-slice version of the Recurring table. It is not a generic nav menu and not the Workflows sidebar.

```text
┌──────────────────────────────┐
│ Recurring                [+] │
├──────────────────────────────┤
│ Nightly code scan       ▶    │
├──────────────────────────────┤
│ Weekly dependency audit  Ⅱ   │
└──────────────────────────────┘
```

Rules:

1. The sidebar uses the shared `CollectionSidebar` shell, header, row metrics, selected/focus states, divider, scrolling, and localized state components, so it reads as the first-column slice of the full table rather than cards, a menu, or a separate navigation rail.
2. It is the first content-region column immediately right of the masthead navigation and is never wrapped inside the detail frame or a centered page container.
3. Sidebar rows link to `/schedules/{definitionId}`; the active row exposes `aria-current="page"`.
4. The sidebar reuses the Recurring table's list query and cached data.
5. Sidebar failures do not block selected detail from rendering, and detail failures do not erase a loaded sidebar.
6. The sidebar header row remains visible during loading, empty, and error states.
7. Rows show an accessible Active or Paused icon, without next-run text; dispatch attention remains in detail and the full table State.
8. Rows must not grow individually based on long descriptions, errors, payloads, or target metadata. Long names clamp; full names remain available through accessible text or title attributes when appropriate.
9. The sidebar has no search box or refresh action. Its localized error state retains Retry.
10. A compact `+` action sits to the right of the Recurring heading, using the same primary-button treatment as Skills.
11. Clicking a spawned Workflow run inside detail navigates to the Workflow detail route and does not change the Recurring sidebar selection.

---

## 12. Detail page composition

The Recurring detail page is a schedule-definition control surface. It uses the shared `EntityDetailFrame` and the Workflow detail composition without implying the schedule definition is itself a workflow execution. Edit, delete, run history, and detail error behavior are defined in `docs/UI/RecurringScheduleDetailsPage.md`.

```text
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ Masthead navigation                                                                    │
├──────────────────────────┬─────────────────────────────────────────────────────────────┤
│ Recurring sidebar        │ Shared entity-detail frame                                  │
│ content-region far-left  │ breadcrumb, title/state/actions                            │
│                          │ summary/facts, tabs, main, optional rail                   │
└──────────────────────────┴─────────────────────────────────────────────────────────────┘
```

The Recurring sidebar and detail frame are workspace siblings. The full composition is fluid and must not be centered inside a narrower page container.

Header content:

| Element | Contract |
| --- | --- |
| Breadcrumb | `Recurring / {schedule name}`. |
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

Recurring schedule actions operate on the schedule definition unless explicitly stated otherwise.

| Action | Surface | Behavior |
| --- | --- | --- |
| Create | Shell or Recurring sidebar heading | Starts recurring schedule creation at `/workflows/new?scheduleMode=recurring`. |
| Open detail | Table row or sidebar row | Navigates to `/schedules/{definitionId}`. |
| Edit schedule | Detail | Edits definition fields such as name, description, enabled, cron, timezone, policy, and supported target parameters. |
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
target summary.

---

## 15. One-off scheduled workflow executions

One-off scheduled workflow executions are intentionally out of scope for the Recurring page.

Rules:

1. One-off scheduled workflows remain in the Workflows table, which may filter by scheduled time and status.
2. A one-off scheduled workflow opens the normal Workflow detail page, where execution-specific steps, logs, artifacts, cost, live logs, and diagnostics stay.
3. The Recurring page must not include one-off scheduled executions. A combined Schedules product with `Recurring` and `One-off` sub-surfaces would be a separate design, not an extension of this workspace.

---

## 16. Empty, loading, error, and permission states

Full table states:

| State | Behavior |
| --- | --- |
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
| Error | Show `Recurring schedule navigation is unavailable.` with Retry; do not block selected detail. |
| Selected item absent from list | Keep the detail route authoritative and show a pinned `Current recurring schedule` row. |

Detail states follow `docs/UI/RecurringScheduleDetailsPage.md`: loading appears beside the sidebar when it is available, and a detail error does not erase a loaded sidebar.

---

## 17. Responsive behavior

Desktop:

1. `/schedules` renders full table mode; `/schedules/{definitionId}` renders sidebar plus detail by default.
2. The shell/workspace list display radio control is available on Recurring routes.
3. Sidebar and detail scroll independently when practical.

Tablet / narrow desktop:

1. The table may reduce visible columns or use column visibility controls.
2. The sidebar may collapse at a breakpoint where detail becomes too narrow; a sidebar hidden by layout must not leave active desktop sidebar controls in the accessibility tree.

Mobile:

1. Use a card-list-to-standalone-detail flow without the desktop list display control or sidebar.
2. Creation remains available in shell navigation.
3. Cards include schedule name, state, cadence, next run, Provider Profile, repository, model, and effort.
4. Mobile detail keeps the same actions and run-history behavior.

---

## 18. Accessibility requirements

Mode-control and sidebar rules above and in `docs/UI/WorkflowListDisplayModes.md` apply. In addition:

1. Route-changing mode switches restore focus deterministically to the page title, selected schedule row, active sidebar row, or detail heading.
2. The full table is named `Recurring schedules` and the sidebar `Recurring schedule navigation`; the sidebar header row is not announced as a selectable schedule.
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

1. The visible nav/page copy uses `Recurring` or `Recurring schedules` rather than ambiguous broad `Schedules`.
2. `/schedules` resolves to full table mode on desktop, starting at the top without an overview control band or schedule counts.
3. The create action has accessible text `Create recurring schedule` and points to the recurring creation flow.
4. The shell/workspace utility region renders the `Recurring list display` radio group on Recurring routes with `No list`, `Sidebar list`, and `Full table` options.
5. Selecting `Full table` from detail navigates to `/schedules` and unmounts the detail pane.
6. Selecting `Sidebar list` from `/schedules` opens the last selected recurring schedule when the filtered table shows it, otherwise the table's first visible schedule.
7. Selecting `No list` on detail keeps the detail route and hides the recurring sidebar.
8. Selecting a schedule from the table navigates to `/schedules/{definitionId}`.
9. Direct desktop visits to `/schedules/{definitionId}` render the recurring schedule sidebar by default; it lists recurring schedules, not workflows, and the active row exposes `aria-current="page"`.
10. Sidebar failure does not prevent authorized detail from rendering, and detail failure does not erase a loaded sidebar.
11. One-off scheduled workflow executions do not appear in the Recurring table.
12. Run-history rows link to Workflow detail when spawned workflow IDs are available.
13. Delete confirmation copy says prior workflow executions and artifacts remain available.
14. Mobile does not expose non-rendered desktop sidebar controls.
15. Keyboard users can operate the radio group and receive deterministic focus after navigation; reduced-motion settings avoid large layout animations.
16. Unauthorized schedules never appear in table rows, sidebar rows, first-row fallback, remembered selections, or pinned current rows.
