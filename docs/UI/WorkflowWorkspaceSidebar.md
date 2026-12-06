# Workflow Workspace Sidebar

Owners: MoonMind Engineering
Canonical for: desktop workflow workspace layout, SPA list-to-detail transitions, workflow sidebar navigation, and mobile workflow list/detail behavior where not superseded by the workflow list display mode contract

**SPA architecture note:** This design assumes the MoonMind dashboard is a persistent single-page application. Internal workflow navigation changes the client route and visible workspace state without reloading the document, remounting the dashboard shell, or asking FastAPI for a route-specific HTML page. FastAPI still serves direct deep links to the SPA shell and still owns APIs, auth, and authorization.

---

## 1. Purpose

MoonMind should make desktop workflow browsing feel like one continuous workspace.

In the default desktop state, `/workflows` shows the full Workflows list with the table, filters, toolbar, pagination, and list-level scanning affordances. When a user clicks a workflow title, the same workspace transitions in place: the selected Workflow Details surface loads into the primary pane, beside the workspace's single contextual sidebar when the list is shown. The browser URL changes to the canonical workflow detail URL, but the SPA shell does not reload.

Returning to the full table closes the selected detail view. The route returns to `/workflows`, the full list occupies the workspace again, and no hidden selected detail remains active in the UI.

On mobile, the split workspace is not used. Mobile keeps the straightforward card-list-to-standalone-detail model, also through SPA navigation when already inside the dashboard.

This document amends the existing UI contracts without replacing them:

- `docs/UI/CollectionWorkspaceLayout.md` is canonical for the masthead navigation, shared collection-sidebar component, workspace geometry, and shared entity-detail frame.
- `docs/UI/DashboardSPAArchitecture.md` is canonical for the persistent SPA shell, client routing authority, route fallback, providers, and same-origin API model.
- `docs/UI/WorkflowsListPage.md` remains canonical for full Workflows list content, filters, table columns, pagination, and mobile cards.
- `docs/UI/WorkflowDetailsPage.md` remains canonical for detail content, tabs, actions, evidence sections, logs, artifacts, and recovery flows.
- `docs/UI/WorkflowConsoleArchitecture.md` remains canonical for API boundaries, workflow concepts, and backend ownership.
- `docs/UI/DashboardDesignSystem.md` remains canonical for visual language, motion, and component styling rules.
- `docs/UI/WorkflowListDisplayModes.md` is canonical for the `hidden`/`sidebar`/`table` list display modes and their shell/workspace control (which replaced separate expand, hide, and open sidebar controls), first-workflow fallback, mode persistence, and the sidebar-as-table-slice visual, accessibility, and state contract.

---

## 2. Product stance

The desktop workflow surface should behave like a modern work-item or conversation console: a scan-first list can become a compact navigation rail, the selected item opens in the main pane, and users can switch related workflows without returning to a full table every time.

Core rules:

1. The workspace is a **presentation and routing composition**, not a new workflow entity.
2. The Workflows list and Workflow Details page are unified under one SPA workspace parent on desktop.
3. `/workflows` remains the canonical full-list URL.
4. `/workflows/{workflowId}` remains the canonical selected-detail URL.
5. Detail subroutes remain canonical child URLs of the selected workflow.
6. Selecting a workflow uses client-side routing and data loading, not a document reload.
7. Choosing the full table exits selected-detail mode and returns to `/workflows`.
8. The sidebar is the one-column table slice defined by `docs/UI/WorkflowListDisplayModes.md`, not the full workflow table squeezed into a rail.
9. The UI must not create a second workflow detail implementation or a second detail data model.
10. The browser still calls only same-origin MoonMind APIs.

---

## 3. Desired desktop interaction in one flow

The primary desktop flow is:

1. User lands on `/workflows`.
2. The full Workflows list renders across the available dashboard content width.
3. User clicks a workflow title.
4. The SPA router pushes `/workflows/{workflowId}`.
5. The dashboard shell and the Workflows workspace parent stay mounted.
6. The workspace shows the saved `No list` or `Sidebar list` choice; with no such choice it opens with the sidebar list.
7. The detail pane shows its route-level loading state until selected workflow data is ready.
8. The sidebar, when shown, remains interactive for switching workflows.
9. User selects `Full screen table`.
10. The SPA router navigates to `/workflows`, the detail pane unmounts, and the full Workflows list expands back into the available workspace.

This should feel like resizing and reusing the same workspace, not like leaving the list page and loading a separate detail page.

---

## 4. Route and SPA state model

Routes remain canonical and workflow-oriented:

| Route | Purpose | Desktop SPA presentation | Mobile SPA presentation |
| --- | --- | --- | --- |
| `/workflows` | Full workflow list | Full list fills the Workflows workspace. No selected detail pane is visible. | Card list. |
| `/workflows/{workflowId}` | Selected workflow detail | Selected detail pane on Chat, with or without the sidebar list. | Standalone detail page. |
| `/workflows/{workflowId}/{tab}` | Detail tab: `execution`, `evidence`, or `details`; retired tab aliases still resolve | Same desktop workspace; detail pane opens that tab. | Standalone detail page on that tab. |

Rules:

1. The selected workflow identity belongs in the path, not in a `selectedWorkflowId` query parameter, so deep links, refresh, browser history, and sharing keep working. Avoiding a document reload does not mean avoiding a URL change.
2. The desktop workspace mode is derived from the route: `/workflows` is full list mode; `/workflows/{workflowId}` and its subroutes are selected-detail mode.
3. The list display mode is UI state. It must not replace route-derived selected workflow state.
4. Full list mode and detail mode must be linkable, reloadable, and shareable.
5. Direct desktop visits to workflow detail URLs show the sidebar unless the saved Workflow display mode is `hidden`.
6. Direct visits to workflow detail URLs on mobile render the standalone mobile detail presentation.
7. Internal workflow navigation uses router-native links or `navigate()`, not `window.location`, full-page `<form>` navigation, or route-specific HTML reloads.
8. Hard browser navigation is reserved for external URLs, downloads, auth redirects, and non-dashboard resources.

---

## 5. Desktop workspace states

| State | Route | Layout |
| --- | --- | --- |
| Full list (`table`) | `/workflows` | Full Workflows list across the available dashboard content width. |
| Detail with sidebar list (`sidebar`) | `/workflows/{workflowId}` and subroutes | Workflow sidebar at the workspace left edge; selected Workflow Details content in the primary pane. |
| Detail with no list (`hidden`) | `/workflows/{workflowId}` and subroutes | Selected Workflow Details content uses the full workspace. |

### 5.1 Full list state

The full list state is the Workflows List page rendered inside the Workflows workspace parent.

Rules:

1. The page keeps the full desktop table, filter controls, active filter chips, toolbar, pagination, and list behavior defined in `docs/UI/WorkflowsListPage.md`.
2. The list uses the full available dashboard content width, not the detail-page max-width container.
3. A workflow title is the primary link to the selected-detail workspace and remains a normal accessible link even if the row is also clickable.
4. Clicking a workflow title performs a SPA route transition to `/workflows/{workflowId}` without unmounting the dashboard shell.
5. The Workflows workspace parent preserves list query state, scroll restoration hints, focus return intent, and cached list data where practical.
6. Full list mode remains optimized for comparing workflows across columns.

### 5.2 Selected-detail workspace state

In selected-detail workspace state, the workspace renders the workflow sidebar (in `sidebar` mode), the selected Workflow Details surface in the primary pane, and any right rail the Workflow Details page owns when width allows.

Rules:

1. The sidebar and detail pane are siblings owned by the Workflows workspace, never rendered inside the detail page's centered content container.
2. The detail pane uses the existing Workflow Details component, data contract, action logic, tab model, and evidence sections.
3. The detail pane may have its own internal readable content width for dense evidence, but the workspace grid itself must not create a large empty margin to the left of the sidebar.
4. Sidebar scrolling and detail scrolling are independent.
5. The active workflow is highlighted in the sidebar.
6. Clicking another workflow in the sidebar uses SPA navigation to load that workflow's detail in the same detail pane.
7. The detail route remains stable when the sidebar list refetches or filters change.
8. The selected detail remains usable if the sidebar list fails to load, and the sidebar remains usable if an optional detail subresource fails.

### 5.3 Returning to the full list

Selecting `Full screen table` exits selected-detail workspace mode.

Rules:

1. It navigates to `/workflows` with preserved list context where possible.
2. The selected detail pane unmounts and is not visibly retained. Widening the list while an invisible detail stays mounted would leave users in ambiguous state.
3. Cached detail data may remain in TanStack Query, but no hidden selected detail is active UI state.
4. Browser Back after returning may reopen the previous detail route because it is a normal history entry; that is browser history, not a hidden selected workflow in full list mode.
5. Focus lands on the Workflows page title, the previously activated workflow row, or the list container according to the focus restoration policy.

### 5.4 Detail with no list

`hidden` keeps the current detail route and removes only the workflow sidebar; selecting `Sidebar list` restores it without changing the selected workflow. Neither state is full list mode.

---

## 6. Component and route ownership

```text
AppShell (dashboard shell)          frontend/src/entrypoints/dashboard-app.tsx
└── WorkflowsWorkspacePage          frontend/src/entrypoints/workflows-workspace.tsx
    ├── /workflows                  WorkflowListPage (workflow-list.tsx)
    ├── /workflows/new              WorkflowStartPage (lazy chunk)
    └── /workflows/{workflowId}     WorkflowWorkspaceShell (components/workflows/)
        ├── WorkflowWorkspaceSidebarPanel   (sidebar mode only)
        └── WorkflowDetailPage              (lazy chunk)
```

Rules:

1. The dashboard shell (`RoutedDashboardPage` and `AppShell`, inside the providers from `frontend/src/boot/mountPage.tsx`) owns the masthead, global utilities, route-level error boundaries, and list display mode resolution.
2. `WorkflowsWorkspacePage` chooses the surface from the path and viewport. `WorkflowWorkspaceShell` composes the sidebar and detail pane as siblings through the shared `CollectionWorkspace`. The detail page must not own the sidebar: a sidebar mounted by the detail page inherits its centered max-width container, which is what produced sidebars with a large empty left margin.
3. The shell lives outside the detail module so the frame and sidebar render while the detail chunk loads. Create and Detail are separate chunks so the list route does not download them.
4. `WorkflowWorkspaceSidebarPanel` owns compact workflow navigation only. It must not duplicate the Workflow Details primary action bar, and actions that mutate executions stay in the existing list/detail action components.
5. Client stores may hold transient workspace preferences, but server snapshots remain owned by query hooks and APIs.
6. `/workflows/new` is reserved for Create: `decodeWorkflowIdFromPath` (`frontend/src/lib/workflowDetailRoutes.ts`) never treats `new` as a workflow ID.
7. Below 768px, or when dashboard config sets `features.temporalDashboard.workspaceShellEnabled` to `false`, detail routes render the standalone detail page.

---

## 7. URL, history, and list context

The workspace should preserve list context without making detail routing ambiguous. Shareable filters, page size, and cursor can be preserved; exact scroll position, stale cursors, and virtualized row windows are fragile, so context is best-effort.

Rules:

1. The workflow ID remains the path parameter. The UI must not add `selectedWorkflowId` to `/workflows` as the selection model.
2. Detail links carry an allowlisted copy of the list query parameters (`workflowListContextParams` in `frontend/src/lib/workflowListContext.ts`); returning to the table reconstructs `/workflows` from them, or plain `/workflows` when there are none.
3. List filters and sort belong in URL search parameters only when they are shareable and safe.
4. Transient scroll position and focus restoration use router state, session storage, or a small client store rather than bloating the URL.
5. If a preserved pagination cursor is stale, the list recovers to the first page with a visible but non-blocking reset.
6. Query parameters must not include secrets, raw prompts, full memo/search attributes, or large detail payloads.
7. Browser refresh of a supported workflow route returns the SPA shell and lets the client route table render the correct state.

---

## 8. Data fetching, cache reuse, and resilience

Desktop detail mode fetches sidebar list data and selected workflow detail data in parallel:

1. Sidebar: `GET /api/executions` with the list-context query from the detail URL, polled at `dashboardConfig.pollIntervalsMs.list` (default five seconds).
2. Selected detail: `GET /api/executions/{workflowId}`, plus steps, artifacts, logs, events, and related runs according to the Workflow Details page contract.

Rules:

1. Detail data loads independently of list data; the selected detail must not depend on the sidebar list request succeeding.
2. Sidebar list failure shows a recoverable sidebar error while leaving the detail pane usable.
3. Detail failure shows the existing Workflow Details error or not-found state while leaving the sidebar usable when possible.
4. If the selected workflow is absent from the sidebar result because of filters, pagination, or stale data, a pinned `Current workflow` row comes from the cached detail snapshot. The shell subscribes to the detail query cache instead of observing the query, because an observer would replace the detail page's fetch options and leave later refetches, such as the one after an action, with nothing to run.
5. Polling or live updates must not steal focus from sidebar or detail interactions, and refetches preserve the active workflow highlight while the workflow still exists.
6. Sidebar rows must never expose workflows outside the current user's authorization scope.
7. Route-specific HTML boot payloads are not the source of workflow list or detail data.

---

## 9. Workflow sidebar contract

The sidebar is a compact desktop navigation rail derived from the current workflow list context. Its header, row metrics, divider, and state frame follow the sidebar-as-table-slice contract in `docs/UI/WorkflowListDisplayModes.md`, and its anatomy is the shared `CollectionSidebar` from `docs/UI/CollectionWorkspaceLayout.md`. It shares list query context and row identity with the table but renders its own compact row, because a full table cannot simply be squeezed into a rail.

Rules:

1. Rows show the workflow title (falling back to the ID or `Untitled workflow`) and a status icon; initializing, planning, executing, and finalizing icons animate unless reduced motion is requested.
2. The `Workflow` header holds a sidebar filter that narrows the loaded rows without changing the list query.
3. The sidebar uses the same authorization and visibility rules as `/workflows` and the list filters carried in the URL.
4. The pinned `Current workflow` row sits above the list, is visually distinct, and must not imply the workflow matches the active filters.
5. `aria-current="page"` marks the active workflow link; rows are ordinary keyboard links with visible focus states.
6. Following a row records `lastSelectedWorkflowId` for first-workflow fallback.
7. Sidebar state does not mutate detail state. Opening another workflow, from the sidebar or with Back/Forward, starts its detail fresh: `WorkflowsWorkspacePage` keys the detail page by workflow ID, so one workflow's notices, errors, open dialogs and selections cannot show on, or submit to, the next. Tab changes keep the ID and that state.
8. The sidebar is mounted at the workspace grid level as the only sidebar beside the primary pane.

---

## 10. Sidebar and workspace controls

The shell/workspace list display radio group (`No list`, `Sidebar list`, `Full screen table`) is the only workspace control. Its semantics, focus behavior, and persistence are defined in `docs/UI/WorkflowListDisplayModes.md`. `Full screen table` must navigate to `/workflows` and unmount the detail (section 5.3); `No list` and `Sidebar list` never change the selected workflow route.

---

## 11. Layout and visual design contract

Workspace geometry is defined in `docs/UI/CollectionWorkspaceLayout.md`. Workflow-specific rules:

1. `WorkflowsWorkspacePage` and the shared `CollectionWorkspace` own the workspace grid; no detail-page max-width wrapper surrounds the split workspace.
2. In sidebar mode, the sidebar starts at the workspace left edge and the detail pane starts immediately after it.
3. Full-list mode uses the same workspace root and expands to one column.
4. Nested readable-width constraints for logs, evidence, markdown, or dense tables apply inside the detail pane, never to the entire workspace.
5. The sidebar width is the table's Workflow column width (`--workflow-list-column-workflow-width`), so switching modes reveals or hides columns to the right instead of resizing the first column.
6. On medium desktop widths, hide optional metadata before shrinking titles below readability.

---

## 12. Motion and loading behavior

The list-to-detail transition should feel like a workspace morph, not a page reload. Mode-change motion is defined in `docs/UI/WorkflowListDisplayModes.md`.

Rules:

1. Loading the detail happens in the detail pane, not by blanking the entire dashboard.
2. The sidebar appears quickly from existing list data when available.
3. Do not animate the detail page with large horizontal translations; on return to the table the detail simply unmounts or fades out.
4. In reduced-motion mode, layout changes snap or use near-instant opacity changes, and loading states avoid shimmer.
5. Hover and focus effects brighten or clarify the target rather than darkening it.

---

## 13. Accessibility requirements

Mode-control and sidebar accessibility are defined in `docs/UI/WorkflowListDisplayModes.md`. In addition:

1. Workflow title links in the full list are keyboard reachable and behave as normal links.
2. The sidebar (`Workflow navigation`) and detail (`Workflow detail`) regions are distinguishable by labelled landmarks.
3. Workflow row links include enough text for screen-reader users to identify the workflow.
4. Hiding or showing the sidebar and returning to the full list move focus deterministically.
5. Color is not the only active, hover, or selected-state indicator.
6. Mobile users do not encounter hidden desktop-only sidebar controls in the accessibility tree.
7. Browser Back and Forward update focus and route state without trapping users in stale panes.

---

## 14. Empty, loading, and error states

| State | Behavior |
| --- | --- |
| Full list loading | Show the Workflows list loading state in the full workspace. |
| Detail loading after selection | Keep sidebar/list context visible; show detail-pane loading state. |
| Sidebar loading | Render cached rows when safe; otherwise `Loading workflows...`. |
| Empty sidebar list | Show `No workflows match the current list filters.`; the mode control stays available. |
| Selected workflow outside filters | Show the pinned `Current workflow` row plus the filtered list message when appropriate. |
| Sidebar list error | Show `Workflow navigation is unavailable.` with Retry; the detail remains usable. |
| Detail not found | Use the existing Workflow Details not-found state; the sidebar remains available when it can load. |
| Return to table with stale context | Show the full list on its first page with a non-blocking reset message. |

Rules:

1. An empty sidebar must not clear active list filters automatically.
2. Sidebar retry retries only sidebar list data; detail retry retries only detail data and relevant subresources. If both fail, each region shows its own recovery path.
3. Returning to the full list remains available while detail is loading or failed.

---

## 15. Mobile behavior

Mobile does not use the desktop split workspace; forcing it onto a phone would degrade both list scanning and detail reading.

Rules:

1. `/workflows` renders the mobile workflow card list.
2. Tapping a workflow card title navigates to `/workflows/{workflowId}` through SPA routing when already inside the dashboard.
3. The workflow sidebar and desktop-only workspace controls are not shown on mobile.
4. Mobile detail pages keep a normal `Back to workflows` or breadcrumb affordance.
5. Browser back returns users to the prior card-list position when possible.
6. Mobile filtering remains the responsibility of the mobile filter sheet or equivalent list filter surface.
7. Mobile users switch workflows by returning to the card list, not through a sidebar.
8. Direct mobile refresh of `/workflows/{workflowId}` still renders the detail route through the SPA shell.

---

## 16. Security and privacy

Rules:

1. The workspace calls only same-origin MoonMind APIs.
2. Sidebar rows are subject to the same authorization and owner scoping as `/workflows`.
3. Filter params must not widen workflow visibility.
4. Sidebar labels, titles, repository values, runtime labels, and status text render as text, never trusted HTML.
5. URL state must not include secrets, raw prompts, full memo/search attributes, presigned URLs, or detail payloads.
6. Direct detail access remains backend-authorized even when the workflow is not visible in the current sidebar list.
7. SPA fallback must not capture API, auth, health, static, artifact, webhook, OpenAPI, or other non-dashboard routes.
8. Client-side route guards are presentation guards only; backend authorization remains required.

---

## 17. Testing contract

Mode-control behavior is covered by the `docs/UI/WorkflowListDisplayModes.md` testing contract. Tests for this workspace should also cover:

1. Desktop `/workflows` renders the full-width workflow list with table columns, and workflow title links point to canonical detail URLs.
2. Clicking a workflow title uses SPA routing; the dashboard shell and `QueryClientProvider` remain mounted across `/workflows` to `/workflows/{workflowId}` transitions.
3. Desktop selection renders the sidebar at the workspace left edge as the only sidebar, with existing Workflow Details content in the primary pane.
4. The split workspace is not wrapped in the detail page's centered max-width container.
5. Detail loading appears in the detail pane while sidebar/list context remains visible, and detail subroutes render inside the same workspace.
6. The active sidebar item is highlighted and exposes `aria-current="page"`; clicking another sidebar workflow loads it in the same detail pane through SPA routing.
7. `Full screen table` navigates to `/workflows`, unmounts the selected detail, and preserves list query state where possible.
8. A selected workflow outside the current sidebar result shows the pinned current-workflow row.
9. Sidebar list failure does not prevent detail content from rendering, and detail failure does not erase a loaded sidebar.
10. Mobile `/workflows` renders cards, tapping a card opens standalone detail, and desktop-only sidebar controls are absent from mobile rendering and its accessibility tree.
11. Unauthorized workflows never appear in sidebar rows, counts, pinned rows, or fallback states.
12. Direct refresh of `/workflows/{workflowId}` returns the SPA shell and renders the selected detail route; API paths and non-dashboard routes do not fall back to the SPA shell.

---

## 18. Non-goals

This design does not require:

1. replacing canonical workflow URLs;
2. implementing workflow detail as an embedded modal;
3. duplicating the Workflow Details page component or its data in a client store;
4. showing all workflow table columns in the sidebar;
5. adding a mobile split view;
6. exposing system workflow browsing through the sidebar;
7. direct browser calls to Temporal, GitHub, Jira, object storage, model providers, runtime providers, or artifact stores;
8. draggable or resizable sidebars;
9. raw Temporal query syntax in sidebar navigation;
10. moving Workflow Details primary actions into the sidebar;
11. making the full list unusable as a comparison table;
12. preserving an invisible selected detail while the UI claims to be in full-list mode.
