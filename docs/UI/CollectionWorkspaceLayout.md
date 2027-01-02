# Collection Workspace Layout

Owners: MoonMind Engineering
Canonical for: dashboard navigation, reusable collection sidebars, workspace geometry, and the shared workflow and schedule entity-detail frame

This document defines durable desired state. Its navigation is a proposed design: the running dashboard still reaches most pages from a Settings dropdown, names the Schedules page Recurring, and has no Review page or direct Security link.

## 1. Purpose

Define where each dashboard page lives, and one desktop composition for MoonMind collection surfaces.

Pages where work happens sit in the masthead, one click away. Pages for setup and occasional checks sit in one Settings list. Pages are named for what MoonMind does, never for a department, a role, or a way of working, so people can organize their own work as they like.

Workflows, Schedules, and Skills share one contextual sidebar system; that sidebar lists entities and must never become page navigation. Detail routes must not mount a second sidebar beside it.

## 2. Non-negotiable geometry

The desktop workspace has two ordered regions below the masthead:

```text
┌──────────────────────────┬───────────────────────────────────────────┐
│ Collection sidebar or    │ Primary page or entity-detail pane        │
│ Settings list            │ fluid workspace; readable widths inside   │
└──────────────────────────┴───────────────────────────────────────────┘
```

1. The permanent masthead holds **Workflows**, **Schedules**, **Review**, **Security**, **Create**, and the **Settings** gear. Every other page is in the Settings list (section 3).
2. A **collection sidebar**, when the route owns one, is the first child of the route workspace and lists only entities from the active collection.
3. The primary pane begins immediately after the left column and consumes the remaining width.
4. A route shows at most one left column, either a collection sidebar or the Settings list, and never places it inside the detail frame.
5. A detail pane may constrain prose, forms, logs, or evidence *inside itself*. Those constraints must never move the left column away from the content edge or create a large empty left margin.
6. Collection sidebars are route-owned and may be absent where the route contract calls for a full-table or focused single-pane presentation.

On tablet and mobile, the collection sidebar may collapse into a drawer or list-to-detail flow. Hidden desktop controls must leave the accessibility tree.

## 3. Navigation contract

The masthead and the Settings list are React-owned by `DashboardShell`, use router-native links, and are the only page navigation. Collection sidebars must not contain or duplicate these links.

| Place | Pages, in order |
| --- | --- |
| Masthead links | **Workflows** (`/workflows`), **Schedules** (`/schedules`), **Review** (`/review`), **Security** (`/security`) |
| Masthead button | **Create** (`/workflows/new`) |
| Masthead gear, named **Settings** | opens Providers & Secrets, with the Settings list beside it |
| Settings list | **Providers & Secrets** (`/settings/providers-secrets`), **Skills** (`/skills`), **Operations** (`/settings/operations`) |
| Settings list, under **Advanced** | **Agents** (`/omnigent/agents`), **Policies** (`/omnigent/policies`), **Run files** (`/artifacts`) |

A page's route does not depend on where it is listed, so moving a page between these places keeps bookmarks and links working.

Masthead rules:

1. Links carry an icon and a text label, with unmistakable active-route treatment. The gear is active on every route in the Settings list, including detail routes.
2. Brand/home control, environment, version, and account utilities stay visually separate from the page links.
3. On phones, one masthead menu holds the same links followed by the Settings list, in the same order. Pages do not repeat the list.
4. Security keeps its Assessments, Targets, and Reports as tabs inside the page. Its link is left out when the deployment does not offer it.

### 3.1 Settings list

The Settings list is a plain, always-visible list rather than a menu, so every page in it can be seen without opening anything.

1. It is the left column of every page it links to on desktop. The open page has `aria-current="page"` and a cue other than color.
2. A Skills detail route shows the Skills sidebar in its place, at the same width, and the breadcrumb `Settings / Skills / {name}` leads back.
3. Pages this deployment does not offer are left out, and so is **Advanced** when nothing is under it. If availability cannot be checked, the list shows every page and says so rather than disappearing.

## 4. Shared collection sidebar primitive

Workflows, Schedules, and Skills use one entity-neutral `CollectionSidebar`/`CollectionWorkspace` primitive with adapters for data and copy. Every adapter supplies:

- region and table-slice labels;
- column header;
- list query and query state;
- row identity, primary text, optional compact metadata, and active state;
- canonical navigation or selection callback;
- filter labels and behavior;
- pinned-current-row behavior;
- empty, loading, error, and retry copy;
- optional page action slot.

Shared anatomy and behavior:

1. labelled navigation landmark;
2. full-width table-compatible header row, outside the scrolling row area so its background meets the divider even with classic scrollbar gutters;
3. optional compact filter/search control;
4. optional pinned current row;
5. independently scrolling rows;
6. active row with visible, non-color-only selection and `aria-current="page"` for route links;
7. localized loading, empty, error, and retry states;
8. right-edge divider and resize/collapse affordance only when the common primitive supports them.

The sidebar is a collapsed slice of its collection list, not a card stack or unrelated menu. All adapters share width, row metrics, header height, padding, border, focus, hover, selected, scrolling, and state components. Entity-specific data remains in adapters; workflow rows must not leak into Schedules or Skills.

### 4.1 Required desktop adapters

| Route family | Sidebar header | Required desktop behavior |
| --- | --- | --- |
| Workflows detail and participating Create surfaces | `Workflow` | Workflow rows and route-derived selection; visible by default on direct detail visits unless the persisted Workflow preference is `hidden`. |
| Schedule detail | `Schedules` | Recurring schedule rows only; visible by default on `/schedules/{definitionId}` unless the persisted Schedules preference is `hidden`. |
| Skills detail | `Skill` | Skill rows and route-derived selection; visible by default on `/skills/{skillId}` unless the persisted Skills preference is `hidden`. |

Workflows, Schedules, and Skills each expose the shared `hidden`, `sidebar`, and `table` modes through the collection list-display control, with independent per-collection state and preferences (see [`WorkflowListDisplayModes.md`](WorkflowListDisplayModes.md)). Edge-rail workspace geometry is shared through the neutral `collection-workspace--edge-rail` modifier rather than per-collection CSS forks.

## 5. Shared entity-detail frame

Workflow detail and schedule detail use one `EntityDetailFrame` composition. The entity adapter supplies labels, status semantics, actions, facts, sections, and data; the frame supplies common structure and styling:

1. breadcrumb/back context;
2. title, subtitle, identity, and status cluster;
3. primary and overflow action placement;
4. compact summary/facts strip;
5. tab or section navigation;
6. main content/evidence slab;
7. optional right facts rail;
8. localized loading, not-found, permission, and error states;
9. focus restoration, sticky behavior, and responsive stacking.

Workflow-specific content includes execution progress, steps, logs, artifacts, remediation, and recovery actions. Schedule-specific content includes cadence, next run, schedule policy, configuration, and spawned-run history. These differences are adapters, not reasons for a second page shell.

Shared detail elements must use the same typography, spacing, surface hierarchy, status-chip family, button placement, tab treatment, facts-rail geometry, error presentation, and responsive breakpoints. Destructive actions remain visually separated and capability-gated.

## 6. Ownership and composition

`DashboardShell` owns the masthead, the Settings list, and global providers. A route-family workspace owns its collection sidebar and primary pane as siblings. The detail component owns only the content inside the primary pane.

```text
DashboardShell
├── MastheadNavigation
└── DashboardContent
    └── CollectionWorkspace or Settings page
        ├── CollectionSidebar or SettingsList
        └── PrimaryPane
            └── EntityDetailFrame | list page | create/preview page
```

Forbidden compositions include:

- `CenteredPageContainer > CollectionSidebar + Detail`;
- `EntityDetailFrame > CollectionSidebar`;
- page-specific copies of sidebar CSS or state components;
- a third place for page links, such as a dropdown of pages on desktop;
- page-navigation links inside a collection sidebar;
- two left columns on one route.

## 7. Tokens and component seams

Shared implementations should converge on neutral names such as:

```css
--mm-collection-sidebar-width
--mm-collection-header-height
--mm-collection-row-height
--mm-workspace-divider
--mm-detail-header-gap
--mm-detail-facts-rail-width

.dashboard-shell
.masthead
.dashboard-content
.collection-workspace
.collection-sidebar
.collection-sidebar__header
.collection-sidebar__row
.collection-sidebar__row--active
.entity-detail-frame
.entity-detail-frame__header
.entity-detail-frame__summary
.entity-detail-frame__tabs
.entity-detail-frame__main
.entity-detail-frame__facts
```

Legacy workflow-prefixed classes may remain temporarily, but new page adapters must not fork them. Tokens and neutral primitives are canonical.

## 8. Resilience and accessibility

Sidebar and detail requests are independent: a sidebar failure must not blank an authorized detail, and a detail failure must not erase a loaded sidebar. Refetches preserve selection and focus. A remembered selection opens only when the visible, filtered and sorted list contains it; otherwise the list's first visible row opens.

All rails, filters, rows, mode controls, tabs, and actions are keyboard reachable with visible focus. Landmarks have entity-specific accessible names. Active state is not color-only. Route changes restore focus deterministically. Reduced-motion settings suppress large layout transitions.

## 9. Acceptance tests

Representative frontend tests must prove:

1. the masthead links to Workflows, Schedules, Review, Security, Create, and Settings; the Settings list links to every other page, in the same order on desktop and in the phone menu;
2. masthead links and the gear share common active/focus behavior, and the gear is active on every route in the Settings list;
3. each route has at most one left column, which is the first content-region column and is not inside a centered/max-width wrapper;
4. Workflow, Schedules, and Skills adapters share the same sidebar shell and state components;
5. direct workflow, schedule, and Skills detail routes show the correct entity sidebar by default on desktop;
6. `/skills` renders the full catalog table, and Skills detail routes honor the persisted display mode;
7. workflow and schedule detail pages render the shared detail-frame regions with entity-specific content;
8. sidebar and detail failures remain localized;
9. mobile removes non-rendered desktop controls from the accessibility tree;
10. screenshots/layout assertions catch a reintroduced large left margin or centered split workspace.
