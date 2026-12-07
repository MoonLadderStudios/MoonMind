# TypeScript System

Owners: MoonMind Engineering
Related: `README.md`, `api_service/static/workflow_console/`, `docs/Workflows/WorkflowArchitecture.md`

---

## 1. Summary

The MoonMind dashboard has outgrown the “single static page with a little JavaScript” stage. The frontend now needs stronger contracts, lower-risk refactors, clearer module boundaries, and a path to continue growing without forcing a full frontend-platform rewrite.

This document defines the **TypeScript tooling and frontend strategy** for MoonMind while **keeping FastAPI-owned server rendering for now**.

The core decision is:

- **Keep FastAPI as the owner of routes, auth, and HTML page delivery.**
- **Adopt TypeScript for all new frontend code.**
- **Use a modern frontend build pipeline for typed client code and componentized UI.**
- **Evolve page by page** instead of rewriting the dashboard in one step (see tracker for sequencing).

This is intentionally **not** a move to a separately deployed SPA. It is a move to a **typed, componentized, server-rendered frontend system**.

---

## 2. Goals

### 2.1 Primary Goals

1. Add strong typing to the dashboard frontend code.
2. Keep the current server-rendered deployment model and FastAPI route ownership.
3. Replace the growing monolithic dashboard JavaScript with a modular frontend architecture.
4. Improve correctness when working with API responses, forms, page state, polling, and mutations.
5. Support incremental migration without blocking active feature work.
6. Keep local development straightforward inside the existing MoonMind development workflow.

### 2.2 Secondary Goals

1. Reduce frontend regressions caused by implicit data shapes and untyped DOM interactions.
2. Make it easier to split UI work across features such as workflows, schedules, settings, and provider profiles.
3. Prepare the frontend for future growth without requiring a second deployment surface today.
4. Preserve deep links, bookmarkable routes, and server-controlled access checks.

---

## 3. Non-Goals

The following are explicitly **out of scope** for this system:

1. Replacing FastAPI/Jinja with Next.js, Remix, or another full-stack frontend framework.
2. Introducing a separately deployed frontend service.
3. Requiring Node-based SSR in production.
4. Converting every existing dashboard page in one PR.
5. Adding a client-side router as the primary routing authority.
6. Creating a shared cross-language type system that removes all backend/frontend duplication.

---

## 4. Architectural Decision

## 4.1 Decision Statement

MoonMind should adopt the following frontend model:

- **FastAPI remains the server-rendered page host.**
- **TypeScript becomes the required language for all new frontend code.**
- **React is used for interactive page islands and page-level client applications.**
- **Vite is used as the frontend build tool.**
- **Server-owned URLs remain canonical.**
- **Client code enhances and hydrates server-rendered pages rather than taking over the application as a full SPA.**

## 4.2 Why This Approach

This gives MoonMind the main benefits it needs now:

- typed UI contracts
- modular code organization
- reusable components
- more reliable async data handling
- better testing options
- modern frontend developer ergonomics

while keeping the current operational advantages:

- one deployment surface
- same-origin API access
- backend-controlled auth and authorization
- simple local startup model
- no separate frontend hosting layer

---

## 5. System Boundaries

## 5.1 What the Server Owns

FastAPI owns:

1. Route definitions and canonical URLs.
2. Authentication and authorization decisions.
3. Initial HTML responses.
4. Navigation shell, page frame, and server-injected boot payload.
5. Static asset serving in production.
6. Optional initial page data for first render when useful.

## 5.2 What the TypeScript Frontend Owns

The TypeScript frontend owns:

1. Interactive controls.
2. Polling and live-refresh behavior.
3. Form state and client validation.
4. Async data fetching for dynamic page regions.
5. Rich page-level UI composition.
6. Mutation flows such as create, update, pause, dismiss, promote, enable, disable, and OAuth session actions.
7. Component rendering for migrated pages.

## 5.3 Routing Rule

**The server remains the source of truth for route ownership.**

That means:

- `/workflows`, `/workflows/new`, `/schedules`, `/settings`, and similar paths continue to be server-routed. (There are no `/manifests` Manifest pages; `/manifests/*` resolves to no route.)
- Client code may update query-string state and in-page filters.
- Client code may enhance navigation behavior where useful.
- Client code does **not** become the canonical source of route resolution in Phase 1.

This avoids paying the complexity cost of a full SPA before it is necessary.

---

## 6. Selected Tooling Standard

## 6.1 Required Tooling

The frontend stack should standardize on:

- **TypeScript** for all new frontend source
- **React** for component composition
- **Vite** for bundling and development server support
- **Tailwind CSS** and **PostCSS** for styling
- **ESLint** for linting
- **Vitest** for unit and component tests
- **Testing Library** for component behavior tests
- **openapi-typescript** for generated API type baselines
- **Zod** for runtime validation at API boundaries when needed
- **TanStack Query** for server-state fetching, caching, polling, and mutation invalidation

## 6.2 Why React

The current pain is not just typing. It is also:

- page complexity
- shared UI behavior
- duplicated control patterns
- repeated mutation and refresh logic
- a growing need for reusable view primitives

React is the most pragmatic choice for modularizing the dashboard without inventing a custom component system around manual DOM updates.

## 6.3 Why Vite

Vite fits MoonMind well because it provides:

- fast local startup
- strong TypeScript support
- straightforward React integration
- clean multi-entry builds
- manifest-based production asset loading
- direct compatibility with a server-rendered backend

## 6.4 Why TanStack Query

The dashboard is primarily a **server-state UI**:

- lists
- details
- polling snapshots
- mutation flows
- status refreshes
- cache invalidation after actions

TanStack Query matches that problem well and should be preferred over ad hoc fetch-plus-repaint logic.

---

## 7. Directory Layout

The frontend source should be moved out of the static asset output directory and into a dedicated source tree.

### 7.1 Proposed Layout

> There is no `manifests-list.tsx` entrypoint or `features/manifests/` tree; they are intentionally absent below.

```text
frontend/
 src/
 boot/
 parseBootPayload.ts
 mountPage.tsx
 entrypoints/
 dashboard.tsx
 dashboard-app.tsx
 workflows-workspace.tsx
 workflow-list.tsx
 workflow-detail.tsx
 workflow-start.tsx
 schedules.tsx
 settings.tsx
 components/
 layout/
 tables/
 forms/
 status/
 feedback/
 features/
 workflows/
 schedules/
 settings/
 authProfiles/
 workerPause/
 lib/
 api/
 query/
 routing/
 format/
 dom/
 errors/
 generated/
 openapi.ts
 styles/
 dashboard.css
 types/
 boot.ts
 ui.ts
 domain.ts
 vite.config.ts
 tsconfig.json
 tsconfig.node.json
 eslint.config.js
```

### 7.2 Production Output

Built assets should be emitted to:

```text
api_service/static/workflow_console/dist/
```

The output directory is a **build artifact location**, not the source of truth for editable frontend code.

### 7.3 Template Location

Server-rendered templates remain in the backend template area, for example:

```text
api_service/templates/
```

If the dashboard templates are split by page, they should remain server-owned.

---

## 8. Build and Asset Pipeline

## 8.1 Production Model

Production remains server-rendered:

1. FastAPI renders the page.
2. FastAPI injects the correct built JS and CSS assets.
3. The browser loads the page.
4. The TypeScript bundle hydrates or mounts the interactive region for that page.

There is **no separate frontend production host** in this design.

## 8.2 Vite Manifest Integration

Vite should build with a manifest enabled.

FastAPI should use a small asset helper that:

1. reads the Vite manifest in production
2. resolves the correct JS and CSS files for the shared dashboard entrypoint
3. injects those assets into the rendered template
4. switches to Vite dev-server module URLs when `MOONMIND_UI_DEV_SERVER_URL` is configured for FastAPI-backed local development
5. **fails loudly** (HTTP 503 with a clear HTML page) when the manifest is missing, the entrypoint key is absent, or referenced files are missing — never a silent blank region under the shell

For local experiments without a built `dist/`, set **`MOONMIND_LENIENT_UI_ASSETS=1`** so the helper emits HTML comments instead of errors.

CI validates the shared dashboard manifest entry in `frontend/vite.config.ts` via **`python tools/verify_vite_manifest.py`** (`npm run ui:verify-manifest`) after a **clean** rebuild (`npm run ui:clean-dist` then `npm run ui:build`).

A small backend utility module should own this lookup, for example:

```text
api_service/ui_assets.py
```

## 8.3 Development Model

In development, the backend should support two modes:

### A. Production-Like Build Mode

- existing static assets continue to work
- new TS pages can be developed with production-like builds via `npm run ui:build`

### B. FastAPI-Backed UI Dev Mode

This mode requires **two processes running simultaneously**:

1. **Vite dev server** — start with `npm run ui:dev` (serves HMR-capable modules on `http://127.0.0.1:5173` by default).
2. **FastAPI with `MOONMIND_UI_DEV_SERVER_URL` set** — for example:
 `MOONMIND_UI_DEV_SERVER_URL=http://127.0.0.1:5173 <fastapi-start-command>`.

When `MOONMIND_UI_DEV_SERVER_URL` is set, `ui_assets()` bypasses the manifest entirely and injects `<script type="module">` tags for `@vite/client` and `/entrypoints/dashboard.tsx` directly from the Vite dev server. The shared entrypoint then reads `payload.page` to lazy-load the requested page module. **Without this env var, FastAPI serves the built `dist/` bundle and live changes from Vite will not appear.**

This preserves server-rendered pages while still giving fast frontend iteration against the real backend routes.

## 8.4 Package Scripts

The root `package.json` may continue to be used initially, but the frontend scripts should become explicit.

Recommended scripts:

```json
{
 "scripts": {
 "ui:dev": "vite --config frontend/vite.config.ts",
 "ui:build": "vite build --config frontend/vite.config.ts",
 "ui:typecheck": "tsc --noEmit -p frontend/tsconfig.json",
 "ui:lint": "eslint frontend/src --ext .ts,.tsx",
 "ui:test": "vitest run --config frontend/vite.config.ts",
 "ui:test:watch": "vitest --config frontend/vite.config.ts"
 }
}
```

## 8.5 Source of truth, CI, Docker, and runtime `dist/`

**Canonical inputs:** TypeScript/React source under `frontend/`, `frontend/vite.config.ts`, and the root npm lockfile are the source of truth for MoonMind dashboard bundles.

**Generated output:** `api_service/static/workflow_console/dist/` (including `.vite/manifest.json`) is generated output only. Do not treat it as hand-maintained source.

### Authoritative builds (correctness)

- **CI** selects a static job running **`npm run frontend:ci`** (typecheck, lint, unit tests, build, manifest verification) and a parallel, pinned Playwright browser matrix according to changed-file impact. Both report directly into the single required **`ci-required`** context. Generated API types remain a separate **`npm run contracts:check`** check, and CI does not upload the unused `dashboard-dist` artifact.
- **Docker / release:** the **`frontend-builder`** stage in `api_service/Dockerfile` removes any pre-existing `dist/`, runs `npm ci`, `npm run ui:build`, and **`python3 tools/verify_vite_manifest.py`**. The runtime image copies **only** that freshly built tree. **Production correctness does not depend** on whatever `dist/` was last committed to git.
- **Shared dashboard CSS:** Tailwind scans **`frontend/src/**/*.{js,jsx,ts,tsx}`** plus the shared React shell templates so the frontend-owned stylesheet imported from `frontend/src/styles/dashboard.css` emits the utilities used by React routes even when **`dist/` does not exist yet**. Do not rely on scanning Vite output alone. See [`docs/UI/WorkflowConsoleArchitecture.md`](WorkflowConsoleArchitecture.md) §5.
- **Runtime:** misconfiguration or a bad deploy still returns **503** with explicit HTML from the workflow console router instead of an empty content area.

### Runtime `dist/`

`api_service/static/workflow_console/dist/` is runtime build output only. It should be rebuilt locally with **`npm run ui:build`** or **`npm run ui:build:check`**, produced in CI as an artifact, and produced in Docker images from source. It is not a checked-in source of truth and contributors should not commit it.

---

## 9. Server Rendering Contract

## 9.1 Page Shell Contract

Each server-rendered page should provide:

1. a stable root element for the page app
2. a page identifier
3. a JSON boot payload
4. any server-rendered fallback or placeholder markup

Example:

```html
<div id="dashboard-app-root" data-page="workflows-workspace"></div>
<script id="moonmind-ui-boot" type="application/json">
 {"page":"workflows-workspace","apiBase":"/api","features":{"oauth":true}}
</script>
```

The HTML shell does not need one script tag per page. FastAPI serves the shared dashboard bundle once, and the bundle chooses the page module from the URL path through the destination registry in `frontend/src/lib/dashboardRoutes.ts`, so client-side navigation and direct loads resolve the same page.

## 9.2 Boot Payload Rules

The boot payload should be:

- JSON only
- minimal
- explicit
- versionable
- page-scoped where possible

The boot payload may include:

- page name
- route params
- initial filters
- feature flags
- auth or capability flags safe for the client
- endpoint URLs
- polling defaults
- initial server-fetched data when useful

It should **not** include arbitrary inline executable logic.

## 9.3 Template Responsibility

Templates should remain simple.

Templates should:

- define structure
- inject assets
- provide root nodes
- provide boot payloads

Templates should not become a second place where application logic grows uncontrolled.

---

## 10. Type System Strategy

## 10.1 Strictness Policy

TypeScript should be configured in strict mode.

Recommended baseline:

```json
{
 "compilerOptions": {
 "strict": true,
 "noUncheckedIndexedAccess": true,
 "exactOptionalPropertyTypes": true,
 "useUnknownInCatchVariables": true,
 "noImplicitOverride": true,
 "noEmit": true
 }
}
```

## 10.2 No-`any` Rule

The default rule is:

- do not introduce `any`
- prefer `unknown` at unsafe boundaries
- narrow explicitly
- validate external inputs

If an escape hatch is temporarily required during migration, it must be localized and documented.

## 10.3 API Contract Types

Generated types should be created from MoonMind’s OpenAPI schema.

Canonical flow:

1. run `npm run generate` to refresh checked-in generated frontend API types
2. let `tools/generate_openapi_types.py` export the FastAPI OpenAPI schema to a temporary file
3. generate TypeScript types into `frontend/src/generated/openapi.ts`
4. use those generated types as the baseline shape for API requests and responses

This reduces backend/frontend drift for core payloads.

`npm run contracts:check` is the canonical verification path used by CI to ensure `frontend/src/generated/openapi.ts` stays synchronized with its backend schema source when OpenAPI-affecting files change. The dashboard `dist/` output is verified by `npm run frontend:ci` and produced from source in CI and Docker.

## 10.4 Domain Types vs Generated Types

The codebase should distinguish between:

- **generated transport types** from OpenAPI
- **UI/domain types** used by components and hooks

Generated API types should not automatically become the final shape used everywhere in the UI.

Instead:

- map transport types into cleaner UI types when helpful
- normalize missing fields and enum variants at the boundary
- keep page components insulated from raw transport inconsistencies

## 10.5 Runtime Validation

Static types do not validate runtime responses.

For unstable, external, or especially important boundaries, use **Zod** validators to:

- parse boot payloads
- validate loosely shaped API responses
- protect against partial rollout mismatches
- safely handle legacy endpoint inconsistencies during migration

---

## 11. Component and Page Strategy

## 11.1 Page Model

The dashboard should move to **page-level entrypoints** rather than one permanently growing frontend script.

Each migrated page gets:

- one server route
- one template
- one TS/React entrypoint
- shared feature modules underneath

## 11.2 Shared UI Layers

Shared UI code should be separated into:

1. **layout primitives**
2. **domain feature modules**
3. **generic form and table components**
4. **status, badge, and feedback components**
5. **API/query hooks**

## 11.3 Coexistence rule

While both codepaths exist:

- legacy dashboard JavaScript may still serve unmigrated pages
- new feature work defaults to the TypeScript system
- legacy JS receives only small fixes until a TS replacement exists for that surface

## 11.4 Client Router Policy

Do **not** introduce React Router as a primary app dependency in the initial TypeScript rollout.

Reason:

- the server already owns canonical routes
- deep links already matter
- access control already belongs on the backend
- the current need is typed modular UI, not client-owned route orchestration

A lightweight helper for reading route params or query strings is fine.

---

## 12. Data Fetching, Polling, and Mutations

## 12.1 Server State Standard

All dynamic backend-backed UI state should move toward a standard query layer using **TanStack Query**.

This should be used for:

- lists
- detail records
- polling snapshots
- action invalidation
- background refresh
- optimistic or semi-optimistic mutation flows where appropriate

## 12.2 Query Key Standard

Query keys should be explicit and stable, for example:

```text
["tasks", "list", filters]
["tasks", "detail", taskId]
["schedules", "detail", scheduleId]
["workerPause", "snapshot"]
```

## 12.3 Polling Policy

Polling should move out of ad hoc `setInterval` usage and into standardized query behavior where possible.

Each polling use case should define:

- refresh interval
- visibility policy
- pause policy
- selection-stability behavior
- mutation-triggered refresh policy

## 12.4 Mutation Standard

Every request, queries and mutations alike, goes through `fetchApiResponse` in `frontend/src/lib/api/client.ts`; a lint rule rejects direct `fetch` elsewhere. A failed response throws an `ApiError` that keeps its HTTP status, parsed `detail` and `code`, because the shared query retry policy (`frontend/src/boot/queryClient.ts`) reads a status-less error as a network failure and would retry a permanent 401, 403 or 404 for seconds before the page shows it. Pages word their message through the helper's `message` argument and branch on `ApiError.status` or `code` rather than on the raw response.

Every mutation path should define:

1. request type
2. response type
3. success feedback behavior
4. cache invalidation behavior
5. retry policy if any

---

## 13. Styling Strategy

## 13.1 Tailwind Continues

Tailwind remains the primary styling layer.

There is no need to replace the existing styling direction just to adopt TypeScript.

## 13.2 CSS Build Ownership

Once the Vite frontend is established, the frontend build should become the canonical owner of page CSS output.

That means the long-term direction is:

- CSS imported from frontend entrypoints or a shared style layer
- Vite/PostCSS handles the build
- old standalone CSS build scripts can eventually be removed

## 13.3 Class Strategy

Use a predictable class strategy:

- shared semantic components for repeated patterns
- utility classes for layout and local composition
- avoid large string-built HTML templates in TS code

---

## 14. Backend Integration Points

## 14.1 Asset Resolver

Add a small backend helper to resolve Vite assets from the manifest.

## 14.2 OpenAPI Export

Add a standard script or tool path for exporting the backend OpenAPI schema for type generation.

Possible locations include:

```text
scripts/export_openapi.py
```

or

```text
tools/export_openapi.py
```

## 14.3 Boot Payload Serializer

If multiple pages need boot payloads, add a small backend helper layer so payload creation is:

- explicit
- testable
- consistent across routes

---

## 15. Incremental adoption

The dashboard now runs on **Vite + React + TypeScript** under FastAPI-owned routes. Historical migration sequencing and completion status live in .

---

## 16. Testing Standard

## 16.1 Required Automated Checks

At minimum, new TS frontend code should have:

1. typecheck coverage
2. lint coverage
3. unit tests for critical formatters, parsers, and hooks
4. component tests for important UI flows

## 16.2 Recommended Test Targets

Prioritize tests for:

- boot payload parsing
- API client normalization
- polling pause/resume logic
- workflow and schedule mutation hooks
- settings and provider profile forms
- route param parsing

## 16.3 Browser E2E

End-to-end browser coverage is valuable but not required to begin adoption.

Playwright may be added later once the typed component system is established.

---

## 17. Operational Rules

## 17.1 New Frontend Code Rule

All new non-trivial frontend code should be written in TypeScript.

## 17.2 Legacy Rule

Do not expand the legacy dashboard JavaScript indefinitely.

Once the TypeScript system exists:

- use TS for new pages and major feature additions
- use legacy JS only for small bug fixes or until that page is migrated

## 17.3 Page Ownership Rule

Every page should have a clearly identifiable owner at the feature-module level, even if the top-level template remains backend-owned.

## 17.4 Build Rule

Do not hand-edit generated frontend build artifacts.

Do not treat `dist/` output as source code.

---

## 18. Risks and Mitigations

## 18.1 Risk: Two frontend systems

MoonMind may run legacy JS pages alongside TS/React pages until migration completes.

### Mitigation

Keep the bridge period explicit. Track migration status by page in the tracker linked at the top of this document.

## 18.2 Risk: Overengineering Too Early

A full client-router rewrite would add complexity that is not yet required.

### Mitigation

Keep server-rendered routes and page-level entrypoints. Solve typing and modularity first.

## 18.3 Risk: API Drift

UI code may still break if backend contracts change unexpectedly.

### Mitigation

Use OpenAPI-generated types plus targeted runtime validation at unstable boundaries.

## 18.4 Risk: Developer Workflow Friction

Adding modern frontend tooling can feel heavier than a single JS file.

### Mitigation

Keep the system small, documented, and convention-driven. Avoid introducing unnecessary libraries beyond the selected standard.

---

## 19. Acceptance Criteria

This design should be considered successfully implemented when all of the following are true:

1. A dedicated `frontend/` TypeScript source tree exists.
2. FastAPI can serve Vite-built assets in production.
3. At least one real dashboard page is fully migrated to the new TS system.
4. The CI pipeline performs UI typechecking, linting, testing, and building.
5. New frontend feature work defaults to TypeScript.
6. The server still owns routes and page delivery.
7. The dashboard is still deployable as a single backend-served application.

---

## 20. Future Evolution

This design keeps the door open for a later decision to move further toward a richer client application if the dashboard outgrows page-level enhancement.

That future decision should be revisited only if one or more of the following become true:

1. frontend routing complexity becomes a primary product concern
2. multiple engineers are working full-time on the frontend surface
3. the UI needs independent deployment velocity from the backend
4. real-time interaction patterns become dominant across most pages
5. server-rendered page ownership becomes a clear bottleneck

Until then, MoonMind should optimize for the simpler path:

- **typed frontend code**
- **componentized UI**
- **server-owned routing**
- **single-deployment architecture**

---

## 21. Recommendation

MoonMind should adopt **Vite + React + TypeScript** as the new frontend system while **keeping FastAPI-driven server rendering and route ownership**.

This is the highest-leverage next step because it improves maintainability and correctness immediately without forcing the project into a heavier frontend deployment model before that model is warranted.
