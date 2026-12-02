# Settings Configuration Pages

**Related design documents:** [Harness, Provider Profile, and Backend Selection](./HarnessProfileBackendSelection.md), [SettingsSystem.md](../Security/SettingsSystem.md), [SecretsSystem.md](../Security/SecretsSystem.md), [ProviderProfiles.md](../Security/ProviderProfiles.md), [ProviderProfileCreation.md](./ProviderProfileCreation.md), [ProviderProfileModelEffortTierSettings.md](./ProviderProfileModelEffortTierSettings.md), [OAuthTerminal.md](../ManagedAgents/OAuthTerminal.md), [DashboardDesignSystem.md](./DashboardDesignSystem.md), [DashboardSPAArchitecture.md](./DashboardSPAArchitecture.md)

Owners: MoonMind Engineering

---

## 1. Purpose

MoonMind Settings is the human-facing configuration plane for instance, provider, secret, and operational configuration.

Settings is a family of sibling dashboard pages, not one large page with a second navigation layer: **Providers & Secrets** and **Operations** are separate pages in the Settings dropdown's **Configuration** group. This gives every configuration surface a durable URL, page title, loading boundary, authorization state, and browser-history entry, removes redundant navigation, and lets each page load only the data it owns.

---

## 2. Scope

This document covers the configuration pages' placement, routes, shell, and failure boundaries; descriptor-driven settings and their save UX; the specialist surfaces; and permission, redaction, accessibility, and unsaved-change behavior.

The detailed Provider Profile create and edit form is described in [ProviderProfileCreation.md](./ProviderProfileCreation.md), and model/effort tier editing in [ProviderProfileModelEffortTierSettings.md](./ProviderProfileModelEffortTierSettings.md). Backend setting eligibility, resolution, persistence, secret storage, provider execution, operational command semantics, authorization, and server validation are described in the backend documents linked above.

---

## 3. Design principles

**One navigation owner.** The Settings dropdown is the only cross-page navigation surface for configuration. A page-local control only changes state inside the current page, such as a Harness filter, a category filter, or an operation subview.

**Pathname owns page identity.** The pathname selects the configuration page. Query parameters may select filters or scope within a page but never select among configuration pages.

**Backend-owned truth.** The backend owns which settings exist and are exposed, their types, validation, sensitivity, effective values, sources, and application semantics. The frontend renders descriptors and submits intent. Provider Profile creation follows the same rule: Harness, Provider, authentication, and creation capabilities determine backend-owned presets, because different providers materialize credentials differently and the browser cannot assume one strategy.

**Data-driven rows.** Settings is a data-driven control plane, not a collection of one-off forms: advanced sections render ordinary settings from catalog descriptors. The frontend branches on descriptor shape (`type`, `ui`, `constraints`, `options`, `read_only`, `sensitive`), not on individual setting keys, so adding a setting does not require frontend work.

**Specialist surfaces.** Provider Profiles, Managed Secrets, OAuth credentials, Source Control connections, and Operations controls are not generic setting rows. They use specialized managers, but their options, capabilities, readiness, and policy constraints still come from backend APIs.

**Progressive disclosure.** Forms lead with understandable choices and reveal low-level details on request, within one form rather than a wizard, route, or parallel credential flow (section 7.1.2).

**References over secrets.** Stored secret plaintext is never rendered, and generic settings do not accept raw credentials. Sensitive relationships use SecretRef pickers, Provider Profile secret-role bindings, or one-way Managed Secret creation and replacement.

**Independent failure.** A failure on one configuration page does not make the other unavailable unless the shared dashboard shell itself is down.

---

## 4. Information architecture

```text
Settings dropdown
  Configuration
    Providers & Secrets
    Operations
```

The two entries are sibling dashboard destinations, not sections of a parent Settings page. The dropdown renders the `Configuration` label once, lists the entries in this order as route links, marks one active entry with `aria-current="page"`, closes after selection, supports the dashboard's keyboard menu behavior, and renders the same group and order in the mobile drawer. The group label is omitted when none of its destinations is visible. Group membership is explicit metadata (not inferred from one destination key) so the label is never repeated or dropped.

While any Configuration page is active, the masthead trigger stays `Settings` with the Settings icon; the active page is communicated by the active menu item, URL, document title, and page header.

There is no Settings landing page, because the dropdown already is the configuration index.

---

## 5. Routes

### 5.1 Canonical routes

| Destination | Route | Destination key | Document title |
|---|---|---|---|
| Providers & Secrets | `/settings/providers-secrets` | `settings-providers-secrets` | `Providers & Secrets \| MoonMind` |
| Operations | `/settings/operations` | `settings-operations` | `Operations \| MoonMind` |

Both use the dashboard's utility-page classification and share a bundle with separate route-owned components. Security is its own workspace in the System menu, not a Configuration page (section 7.2).

### 5.2 Default entry point

`/settings` resolves to Providers & Secrets with replacement history, keeping approved page-local filters. Protected operator admission is shared by both Configuration pages; no account permission list selects a destination.

### 5.3 `section` query parameter

`section` carries no page identity in client routing. A `?section=` value on `/settings` or a canonical route is ignored and does not select, restore, or override the page; `/settings?section=operations` simply resolves through the default entry point. No redirect table maps old `?section=` values, because doing so would let stale internal links keep working and hide them.

The settings API separately uses `section=user-workspace` as catalog classification (section 8). That server-side parameter is unrelated to client routing.

### 5.4 Redirected paths

Standalone paths users may have bookmarked redirect with replacement history:

| Path | Target |
|---|---|
| `/secrets` | `/settings/providers-secrets` |
| `/workers` | `/settings/operations` |
| `/settings/user-workspace`, `/settings/instance` | `/settings/operations#advanced`; assessment project/authorization anchors and `authorizationRef` go to Security → Targets, new-work-default and `workflow.*` anchors to Providers & Secrets → New Work Defaults, and other anchors are kept |
| an unknown older Settings alias | the default entry point |

These are client redirects so fragments survive. Redirects keep page-relevant query parameters and drop ones that no longer mean anything on the target. A backend failure stays on its destination with readable errors.

### 5.5 Page-local URL state

Page-local filters may use query parameters, for example `/settings/providers-secrets?runtime=codex` or `/settings/operations?status=paused`. Advanced settings have no URL-owned filters; stale `scope` and `q` parameters are dropped on redirect and navigation.

Sensitive values never enter paths, query parameters, browser history, page titles, or navigation telemetry.

---

## 6. Shared page shell

```text
ConfigurationPage
  PageHeader
  PageStatusSummary
  PageContent
  PageDiagnosticsOrAudit
```

There is no `SectionSwitcher`, tab list, segmented destination control, destination radio group, or duplicate Settings sidebar.

The header shows an optional `Configuration` overline, page title, short description, and deployment context. Page-scoped warnings explain degraded persistence, catalog loading, authorization, or operations; diagnostic and audit links appear when authorized.

| Page | Status summary emphasis |
|---|---|
| Providers & Secrets | only what blocks or degrades a launch: blocked profiles, broken bound secrets, a new-work default that can't launch, and permissions that disable an action; renders nothing when every check passes |
| Operations → Advanced | overrides, pending application, locked settings, validation diagnostics |
| Operations | worker state, drain or pause status, queue and runtime health, pending commands |

Pages do not load unrelated datasets to build a global health summary on every route.

### 6.1 Unsaved changes

Dropdown navigation is real route navigation. When the current page has a dirty draft, the page offers `Stay` and `Discard and leave`, does not mark the destination active until navigation succeeds, preserves the draft on cancel, and navigates immediately when the page is clean or saved. Leaving the page discards every draft on it.

Switching an editor in place (editing another Provider Profile, changing the Harness filter, selecting another Source Control connection or form, or editing another Managed Secret) asks only when the draft being replaced is dirty, offers `Stay` and `Discard and continue`, and discards only that draft; other editors on the page keep theirs.

### 6.2 Responsive behavior

Configuration pages follow the [shared responsive layout contract](./DashboardDesignSystem.md#135-shared-responsive-layout-contract), which also names the browser tests that check these pages for overflow, reachable actions, gutters, and the centered measure. On narrow viewports, saved Provider Profile and Managed Secret records stack each label above its value with actions below. This is CSS on the same table, not a second list, so records keep one owner; because stacked rows clip overflow, a profile's actions menu opens in place. Tier rows keep the group name in the legend with Duplicate/Remove in a separate wrapping action area.

---

## 7. Page responsibilities

### 7.1 Providers & Secrets

This page contains, in this order:

- a problem alert, rendered only when a launch check fails (section 6);
- Provider Profiles, the durable Harness/Provider connection and launch configuration, with model and effort tier policy editing inside the normal profile editor, OAuth-backed lifecycle entry points, and credential health, readiness, and Harness/Provider binding diagnostics (Backend provenance lives in execution details);
- **Defaults for new work**: one **Default for new work** picker backed by the Default Harness and Default Provider Profile instance settings, listed in full in the advanced new-work defaults disclosure;
- Managed Secrets, secret health, and SecretRef role bindings and validation; and
- **Source Control** connections for repository access, kept separate from Provider Profiles.

New agent work that selects neither a harness nor a profile uses the Default Provider Profile if set, otherwise the Default Harness (OpenCode, Codex, or Claude Code; stored `omnigent` is OpenCode on the Omnigent Backend). Launch choices take precedence. `Preferred for <Harness>` (stored as `is_default`) only marks the preferred profile within its harness. With no Default Provider Profile set, a launch uses the Default Harness's enabled profiles ordered by preference, then priority, then profile ID. Proven tool-only work with no authored agent selection runs on the installed tool worker without the saved model account ([selection design](./HarnessProfileBackendSelection.md)).

The Defaults card groups its choices by harness. Each group lists the harness’s preferred-profile choice, or OpenCode basic (`omnigent` with no profile), then that harness’s saved profiles. Supported OpenCode profiles remain selectable; disabled profiles and missing or custom saved values remain visible. Choice semantics, including mismatched saved pairs, follow the [selection design](./HarnessProfileBackendSelection.md); for a mismatched pair the saved profile is effective, and choosing its profile option explicitly stages harness alignment. Every Save sends changed writable values in one `PATCH` and checks both edit-baseline versions, including an unchanged or locked companion. A partially locked pair still allows choices that preserve the locked value; incompatible options are disabled and the lock reason stays visible. Cancel restores the saved pair.

The label, picker, and Save action stay together, with one line below naming the saved and drafted selections, such as “Default for new work: codex_openai_oauth (Codex) → Claude Code (preferred profile)”. The advanced-settings link opens the New Work Defaults disclosure, which keeps independent controls and inherited-value reset previews alongside ordinary advanced-row detail (section 9). Background refreshes preserve drafts and versions; conflicts refresh the saved baseline and versions while preserving the selected pair for explicit resubmission, only while the validated draft remains current. A concurrently saved matching pair needs no retry. Validation issues stay below the picker; blockers elsewhere use the catalog title or “Other setting” and an advanced-defaults link. Success is a toast.

Each saved profile row shows identity (the provider account email of a subscription login, then Harness, Provider and credential method on one line), the model tiers, the weekly usage reading, and one status pill that answers whether the profile can launch; the reason, a broken bound secret, and a Reconnect action appear in the row only when it cannot. The email stays in the row because it is how the operator tells which subscription a profile signs in as. One toggle per row opens its details: the provider account's organization and plan, every reported usage window, the full tier mapping, capacity, credential source, materialization, OAuth volume and mount path, cooldown, SecretRefs, and diagnostics. Row actions sit in the shared ellipsis actions menu; pending or readiness-blocked actions stay listed under Unavailable with their reason, and Delete asks for confirmation. The create form opens from **Add profile** and shows directly only when no profile is listed.

Managed Secrets lists stored secrets one per row, with a copy control for the `db://` reference and Edit, Rotate and Delete in the shared actions menu; a disabled secret keeps **Re-enable** in its row. Add, Edit, and Rotate dialogs keep errors with drafts and confirm discards. Broken secrets load Usage automatically; changes refresh profile readiness and default warnings without hiding unrelated blockers.

Action results on this page (saved, reset, enabled, deleted) are toasts. A problem that lasts until someone fixes it appears in the problem alert and on the affected row, never as a toast.

A page-local Harness filter offers **All harnesses** plus backend-supported Harness choices. It narrows the visible profiles, while the problem alert always checks the full collection; an alert link to a hidden row clears the filter first. The `runtime` URL parameter and `runtime_id` API values remain the inputs for Harness ownership; they do not select a Backend.

#### 7.1.1 Source Control connections

The Source Control section lists the repository connections the operator can manage, including disabled ones, one per row with each connection's name, credential kind (personal access token, GitHub App installation, or deployment credential), permissions, lifecycle, and explicitly assigned repositories. Rows start collapsed; opening one shows its validated App account and installation, repository assignment, **Test connection**, and **Edit connection**. A connection with no assigned repositories grants no repository access, and the section says so.

- **Add token connection** asks for a name, a GitHub personal access token, and whether publishing is allowed. Publishing grants the read, write, branch-write, review-request, and issues operations on the connection and every assigned repository; issue collaboration (labels, comments, issue reads) uses the default connection's `issues` operation. A connection recorded with the first four operations still shows as publishing, and turning publishing off removes every publishing operation except read. The server stores the token as a Managed Secret in the connection's own transaction (`POST /api/v1/repository-connections/pat`). The connection ID is derived from the name and never suffixed; a clash is a conflict the operator resolves by renaming.
- **Connect GitHub App** asks for a name, the App name from its GitHub URL, the App ID, and explicit `owner/repo` names, then sends the operator through the existing enrollment begin/callback ([repository access design](../RepositoryAccessAndWorkspaceDesign.md#12-operator-experience)). The App identity and signing-key reference are derived server-side unless supplied on the advanced path. On return, the page completes the callback once and strips `installation_id` and `state` from the URL. An empty scope, mismatched installation, unavailable repository, or redirect never becomes wildcard authority.
- **Edit connection** renames, toggles publishing, or replaces a token with compare-and-set on the loaded policy revision. A conflict keeps the non-sensitive draft and reloads the connection. After an ambiguous update, the form checks the audit receipt for its exact request identity, because another editor's revision increase is not proof that this update committed.
- **Disable connection** stops new use without deleting records, secrets, or shared App installations, so it needs no confirmation: **Enable connection** allows new use again with the same credential and assignments.
- **Assign repository** verifies `owner/repo` through the connection's own credential before saving the provider repository ID. Every assignment inherits the connection's permissions, including later changes; there is no per-repository publishing toggle. GitHub or GitLab still enforces the credential's actual access. The v1 API ignores legacy per-assignment `operations` inputs and returns the connection permissions in that field for cached clients. If GitHub is unavailable, existing assignments and the draft are unchanged.
- **Test connection** (`POST /api/v1/settings/github/token-probe` with `connectionId`) reads one repository using only the selected connection. It checks only repositories the connection admits (a token connection's assignments or a GitHub App's permitted repositories, compared case-insensitively); anything else is reported as not checked before any credential is read, because a token can usually see more repositories than its connection admits. Probes stay on the connection's deployment-trusted API host. Results distinguish verified, denied, not found (GitHub hides unshared private repositories), and unavailable, and tell an empty repository from a missing branch. Outages and throttling are unavailable rather than denied; a throttle stops remaining checks and shows a retry delay from GitHub's retry signal or a bounded fallback. The result shows the remote default branch, separates GitHub-reported permission metadata from tested reads, and labels write access as untested because the probe never writes. A request without `connectionId` is rejected rather than falling back to an ambient token.

Each create, save, disable, enable, and assignment carries a stable `requestId`, reused on retry after an uncertain outcome. After a lost acknowledgment the page reads the connection back and shows the committed record before offering another create, instead of blindly resubmitting a POST. A retried disable or enable that a later change already reversed is rejected as superseded rather than answered with the other outcome. Test results are tied to the selected connection, its policy and credential revisions, its permitted repositories and assignments, and the test inputs: responses for a deselected connection or an earlier request are discarded, and changed inputs mark a displayed result as stale. Tokens live only in the password field until submission and are cleared after transfer, cancellation, or session loss; they never appear in URLs, query caches, or responses, and responses never include SecretRefs. Active token, App, edit, and assignment drafts participate in the Stay/Discard guard.

#### 7.1.2 Provider Profile creation

Creation uses one standard form with progressive disclosure, described in [ProviderProfileCreation.md](./ProviderProfileCreation.md). The visible decisions are: Profile ID (auto-suggested, reviewed before creation), Harness and Provider (backend-owned choices, Provider scoped to Harness), optional account label, authentication method and connection action, model and effort tier policy, max parallel runs, and an optional `Preferred for <Harness>` intent when readiness permits. `Show advanced options` reveals credential plumbing, rate-limit, routing, and launch-shaping detail.

- Choice discovery reuses creation-capability authority, so it works before any profile or launch-ready host exists. The Settings Harness filter can seed a permitted creation Harness but does not redefine saved ownership.
- The Harness control submits a harness `runtime_id` (`codex_cli`, `claude_code`, `opencode`), never the Backend `omnigent`.
- Persistence, connection, activation, and launch readiness are separate outcomes. If creation succeeds but enrollment fails or is canceled, the page identifies the saved profile and offers its setup recovery action instead of prompting another creation.

#### 7.1.3 Provider Profile editing

Editing uses the same form. Initial advanced-options state, the collapsed effective-policy summary, and draft preservation are described in sections 3 and 7 of [ProviderProfileCreation.md](./ProviderProfileCreation.md); connection and readiness are shown separately from that summary, so `Using recommended settings` does not mean connected or launch ready.

### 7.2 Advanced settings and Security

New-work Harness, publish mode and Provider Profile defaults belong to Providers & Secrets → New Work Defaults; Create preselects their saved values and a submission that omits one falls back to it. Remaining descriptor-driven controls belong to Operations → Advanced. Both retain the same catalog keys, validation, reset, audit and draft guards. Collapsing a disclosure retains an edited draft. Browser-local Dashboard preferences can be reset in Operations without changing server configuration.

Security is a separate workspace, reached from the System menu, with Assessments, Targets and Reports. Targets reuses the saved assessment project/environment and authorization editors. Target context does not confer access; authorization remains a separate, explicit grant with validity and scope. Assessment launches and resumptions use existing workflow admission and detail actions, not a second runner. Reports link to retained evidence rather than copying it into another store. When the preset catalog is disabled, Assessments and Reports still load direct security assessment work and state that preset-based history is unavailable. Access checks remain those of the corresponding settings resources.

### 7.3 Operations

This page holds explicit administrative commands and statusful controls for worker pause and resume, drain and quiesce, queue and runtime health, maintenance mode, authorized deployment or runtime updates, recent operational audit actions, and bounded diagnostic switches.

Each command card shows current state, expected impact, permitted actions, disabled reasons, confirmation and reason requirements, pending transitions, last actor and time, failure state, and recovery or resume action. Commands are not modeled as boolean preferences.

The MoonMind update card submits to the standalone deployment controller with one request identity per update intent, as described in [Docker Compose Deployment Update System](../Steps/DockerComposeUpdateSystem.md). History shows each operation's identity, requested and installed image, status (`UNKNOWN` when unreadable), original error, attempt log, and verification checks, with Retry for a failed operation. The card keeps polling with bounded reads while an operation is queued or running, so a reload or API restart reconnects to the same operation. When no controller is installed or it does not answer, the card says so, disables dashboard submission, and points to `./tools/update-moonmind.sh`. Updates recorded by the earlier workflow-based updater appear as read-only history with run and log links and no rollback; their shared disclaimer is shown once. History lists the latest few operations and any still running, with older entries behind a disclosure, and timestamps render in local time with the ISO value in the tooltip. The command catalog omits commands that already have their own form and keeps unavailable commands behind a disclosure.

The page title `Operations` is distinct from any broader dropdown group with the same label; the group classifies destinations, while this page owns configuration and administration controls.

---

## 8. Data loading boundaries

| Page | Primary data |
|---|---|
| Providers & Secrets | Provider Profiles, Managed Secrets, Source Control connections, OAuth state, readiness, creation capabilities and presets, and the shared catalog for new-work defaults |
| Advanced sections | catalog descriptors, effective values, overrides, diagnostics, audit metadata |
| Operations | worker state, queue and runtime health, operation capabilities, command history |

Each route loads its own first-screen data, with regional loading states and URL-owned filters. Expensive diagnostics, audit timelines, and graphs load on demand.

Provider creation queries carry their runtime/provider/authentication identity to reject stale responses. Failed discovery preserves unrelated content and offers no unsupported manual-entry fallback.

Advanced settings and the curated Defaults card use the settings API in `api_service/api/routers/settings.py` (catalog requests pass `section=user-workspace`); its endpoints and concurrency rules are described in [SettingsSystem.md](../Security/SettingsSystem.md#persistence-apis-and-concurrent-changes).

---

## 9. Descriptor-driven advanced rows

A descriptor (`SettingDescriptor` in `api_service/services/settings_catalog.py`) carries enough metadata for the frontend to render and explain a setting without key-specific logic. Several fields drive specific row behavior: `active` and `pending_value` separate an applied value from an accepted-but-pending one; `affected_process_or_worker` and `completion_guidance` say what a pending change is waiting on and what completes it; the `requires_*` flags produce application warnings before and after save; `order` makes row order deterministic; `secret_role` enables role-aware SecretRef controls; `depends_on` produces dependency warnings; and `audit` describes value redaction for audit history. The two new-work defaults omit audit-history controls. The backend can add fields, but removing one the UI renders breaks these behaviors. Which apply modes report a pending state is described in [SettingsSystem.md](../Security/SettingsSystem.md#activation-and-operations).

Controls follow descriptors: toggles for booleans, option selects for enums, bounded number inputs, tag editors for lists, structured object editors, and role-aware SecretRef controls. Sensitive values use specialist editors; read-only or unsupported settings show a value and reason. Clearing a number means `null` only if it has no default; otherwise it is invalid, never silently `0` or `null`. The profile picker lists saved profiles and `Not set`, retaining a missing saved ID as not found.

Each advanced row shows its title, description, control, override and activation state, validation, diagnostics, and affected systems. Details contains the key, source, and apply mode. Audit history is available for settings including the new-work defaults; reset appears when allowed. Filtering by text, category, modification, read-only state, diagnostics, source, activation, or secrets does not confer authorization.

Before save, the advanced section shows changed keys, old and proposed values, validation, expected versions, affected systems, application requirements, dependency warnings, and redaction behavior; the backend preview is authoritative. Curated cards on other pages, such as Defaults for new work, show old and proposed values in their Save bar and validation under each row, and save through the same `PATCH`. Drafts are keyed by setting key and cleared after a successful save, explicit discard, confirmed route departure, or incompatible catalog-version change. Drafts are not persisted to local storage, since they can contain sensitive metadata.

Removed settings, such as the former Skill policy and canary controls that nothing enforced, keep historical overrides only as [removed-setting diagnostics](../Security/SettingsSystem.md#242-removing-settings); they do not affect Skill resolution or prevent saving current settings.

### 9.1 Version conflicts

Saves submit `expected_versions` with the changed keys, so `PATCH` rejects the write with `version_conflict` when another change landed after the page loaded. This is a normal concurrency outcome, and the page handles it by stopping the save without partial local writes, reloading the affected descriptors, naming the affected keys, showing the latest value beside the proposed value, and requiring explicit resubmission with refreshed versions. It never auto-retries with the stale version or silently overwrites the concurrent change. Unaffected keys keep their drafts.

---

## 10. Admission, availability and failure states

Shared server-side operator admission protects Configuration pages and APIs. The dashboard carries no human roles or settings permission list. Destination metadata controls navigation visibility, while each page fetches its instance resources and reports denied access or backend failure in place. Navigation visibility is not authorization.

| Backend state | UI behavior |
|---|---|
| deployment-locked or read-only setting | Read-only row with reason |
| sensitive audit value | Redacted value; safe SecretRef metadata remains readable |
| operation unavailable | Current state visible, action disabled with reason |
| denied request | Structured error, no automatic destructive retry |
| backend unavailable or missing configuration | Region-specific error; unrelated content remains usable |

Loading placeholders do not imply values are default, unset, permitted, or healthy. Empty states explain the next authorized action. Failures identify the affected page or region and keep unrelated content.

---

## 11. Secrets, validation, and explainability

Managed Secret creation and replacement accept plaintext only for one-way submission; afterwards the field is cleared and only metadata and validation state are shown. The UI may display an authorized SecretRef such as `db://github-token` or `env://GITHUB_TOKEN`, never its plaintext target. Provider Profile advanced fields use role-aware SecretRef controls rather than raw JSON, and OAuth volume identifiers and paths come from dedicated backend flows.

Client validation may use descriptor metadata for required values, bounds, option membership, length, simple patterns, SecretRef shape, and obvious type errors; backend validation is authoritative.

Advanced settings show source and application metadata from the backend. Pending accepted values stay visible until active.

---

## 12. Accessibility

The configuration pages provide keyboard access to the dropdown, route links, page-local controls, and dialogs; visible focus and Escape-to-close; the same destination order on desktop and mobile; one active route exposed with route semantics; focus moved to the new page heading where appropriate; associated labels, descriptions, and errors; no reliance on color alone; confirmation and focus restoration for destructive operations; and readable long keys, SecretRefs, and profile identifiers.

The destination links are links, not `role="tab"` or radio controls, because they navigate to separate documents. The Provider Profile `Show advanced options` control is a native checkbox tied to an expandable form region; it is local form state, not navigation.

---

## 13. Extending Settings

Ordinary instance settings use backend descriptors (section 9), persistence, and catalog/save/reset coverage. Curated cards reuse those descriptors and APIs; new control types need frontend work.

A distinct user goal with independent data loading may warrant another route; a small settings group belongs on an existing page.

Patterns the design avoids, and why:

- page-local tabs, radio cards, pills, segmented controls, sidebars, or cards repeating the two destinations, and `?section=` as page identity — they duplicate the dropdown's navigation;
- eager loading of every configuration dataset — it breaks independent failure and page-scoped loading;
- frontend copies of defaults, validation, or authorization — the backend owns these, including on curated cards;
- a second provider-creation wizard or duplicate Harness/Provider catalog — one form and one choice authority;
- policy summaries inferred only from authentication-method availability, unconditional `enabled: true` for credential-required profiles, or a global fallback credential source — each misreports readiness;
- plaintext credential inputs in generic settings, raw SecretRef JSON as the primary credential UX, freeform `clear_env_keys`, and silent fallback for broken SecretRefs — they weaken secret handling; and
- boolean-preference treatment for operational commands — commands have state, impact, and confirmation.

---

## 14. Ownership structure

**Destination registry.** Section 5.1 lists the two destinations. The client registry (`frontend/src/lib/dashboardRoutes.ts`) and server registry agree on entries, groups and order; the runtime skew check compares keys, paths and capability keys.

**Route and state ownership.** Each route owns its component, loaders and local state: Harness filtering on Providers & Secrets, worker commands on Operations. Bundle sharing does not mount sibling managers or introduce internal page switching.

**Component ownership.** Providers & Secrets owns profile/secret editors, the compact Defaults card, and the generated new-work default rows; Operations owns remaining advanced rows and commands. Both reuse catalog helpers, generic profile pickers, draft guards and audit rendering. Security owns the assessment workspace and editors.

### 14.1 Tests

| File | Covers |
|---|---|
| `frontend/src/entrypoints/settingsRedesignConformance.test.tsx` | route resolution and titles, `/settings`, `?section=`, `/secrets`, `/workers`, and alias redirects, dirty-draft departure after successful and failed saves, and the structural guards in sections 12 and 14 |
| `frontend/src/components/settings/providerProfileRedesignConformance.test.tsx` | Provider Profile creation matrix, progressive disclosure, tier integration, existing-profile compatibility |
| `tests/unit/api/routers/test_dashboard_destination_registry_agreement.py` | agreement between the server destination registry and `frontend/src/lib/dashboardRoutes.ts` |
| `frontend/src/entrypoints/settingsRoutes.test.tsx`, `settingsDraftNavigation.test.tsx`, `settingsInstance.test.tsx`, `dashboard.test.tsx` | per-page routing, draft navigation, advanced rows, and shell behavior |

Focused commands:

```bash
npm run ui:test:settings-redesign
./tools/test_unit.sh --python-only tests/unit/api/routers/test_dashboard_destination_registry_agreement.py
```

These run in CI through the frontend and unit suites. Component tests do not replace backend contract tests or live credential verification.
