# Combined Stack Validation and Rollback

Release support and default promotion are separate from successful local stack
startup. The authoritative phase, evidence requirements, support statuses, and
direct-runtime retirement gates are defined in
[`CodexSupportAndCutover.md`](./CodexSupportAndCutover.md). Local validation must
not promote a rollout phase without the protected-live artifact required there.
Promotion binds every `codex-omnigent-support-matrix/v1` row to independently
re-validated observed evidence: the mounted
promotion document names the support-matrix version, covered rows, image
digests, architecture, and the exact evidence generation and expiry, and the
launch boundary re-parses each artifact's observed per-row result before it
authorizes any phase above the deployed one. Rollback to an earlier deployed
phase stays available without rewriting those immutable per-run snapshots.

**Document Class:** Canonical declarative  
**Audience:** Local and self-hosted MoonMind operators  
**Authority:** Operator-facing startup, validation, rollback, and troubleshooting behavior for the combined MoonMind plus Omnigent Docker Compose stack  
**Owning Surface:** Canonical `docker-compose.yaml`, its supported profiles, and workflow-requested on-demand hosts  
**Related Docs:** [MoonMind Architecture](../MoonMindArchitecture.md), [Omnigent Adapter](OmnigentAdapter.md), [Omnigent Host OAuth](OmnigentHostOAuth.md), [Omnigent Conformance](ConformanceAndLiveSmoke.md), [Authentication Contracts](../Security/AuthenticationContracts.md) (authoritative MoonMind user-auth modes, identity, session, and error semantics; runtime-server `OMNIGENT_AUTH_*` variables never select MoonMind auth)

> [!NOTE]
> MoonMind application login (`AUTH_PROVIDER`: `accounts` | `oidc` | `header` |
> explicitly restricted local `disabled`) is independent of the host
> credentials described below. Model Provider Profile OAuth, GitHub/runtime/worker
> credentials, and Omnigent host-auth lifecycles are not application-login
> cleanup targets and are never repurposed as user credentials. Retired
> selectors (`keycloak`, `default`, `google`, `local`) fail at startup with migration
> guidance.

## Purpose

This guide defines the normal operator path for starting, checking, troubleshooting, and rolling back the combined MoonMind plus Omnigent stack without unexpectedly deleting existing MoonMind, Omnigent, OAuth, or workflow data.

Codex and Claude Code OAuth work runs only on workflow-requested on-demand
hosts: the MoonMind worker launches one after durable lease acquisition, with one
selected OAuth Provider Profile, and removes it during cleanup. These hosts use
stock compatible Omnigent server/host behavior; no Compose service hosts agent
execution. Deployments that still enable static host profiles migrate as
described in [Migrating From Static Hosts](#migrating-from-static-hosts).

## Host Access

The combined stack exposes MoonMind's API and dashboard on:

```bash
http://localhost:7000
```

Omnigent's server and UI are exposed on:

```bash
http://localhost:8000
```

Operators should treat these host ports as the documented local access points. Inside the Compose network, services may call MoonMind or Omnigent by their service-local URLs.

The default Compose configuration derives local Omnigent browser-origin settings from `OMNIGENT_PORT`. The local allowlist covers `localhost`, `127.0.0.1`, `host.docker.internal`, and the Compose-time `HOSTNAME` / `COMPUTERNAME` values when present. For a different browser-visible hostname, set `OMNIGENT_ACCOUNTS_BASE_URL` to that exact origin. Set `OMNIGENT_WS_ALLOWED_ORIGINS` explicitly only when additional trusted browser origins are required.

## Default Startup

For a normal combined-stack startup, run:

```bash
docker compose up -d
```

This is the default path for local and self-hosted operators. It starts MoonMind, Omnigent, and required local dependencies using the repository `docker-compose.yaml`. The bundled Omnigent server runs in its single-user posture (`OMNIGENT_AUTH_ENABLED=0`): it serves every request as its local user, so MoonMind needs no Omnigent credential. Anyone who can reach the server, including its published `OMNIGENT_PORT`, has full control of it.

Optional services are selected through `COMPOSE_PROFILES` or an explicit `--profile` flag, for example `docker compose --profile temporal-ui up -d temporal-ui` for the Temporal web UI. Do not set `COMPOSE_FILE` to retired OAuth-host overlays.

Production and credentialed conformance may set complete immutable references:

```dotenv
OMNIGENT_IMAGE_REF=ghcr.io/omnigent-ai/omnigent-server@sha256:<digest>
OMNIGENT_SHARED_HOST_IMAGE_REF=ghcr.io/moonladderstudios/omnigent-host-moonmind@sha256:<digest>
```

These `*_IMAGE_REF` values take precedence over the bootstrap-compatible
image/tag pairs. Codex, Claude Code, and OpenCode on-demand hosts launch the
shared host image that owns the MoonMind tools. When on-demand hosts are
enabled, production and credentialed conformance must pin both images. A
selected policy or conformance profile that requires immutable images must fail
rather than fall back to mutable tags.

## Existing-Volume Validation Startup

When validating an existing PostgreSQL volume or investigating database initialization behavior, bring the stack up in this explicit order:

```bash
docker compose up -d postgres
docker compose up omnigent-db-init
docker compose up -d api omnigent
```

This sequence keeps database startup, Omnigent database initialization, and application startup separate enough to inspect failures without removing existing volumes. Do not delete PostgreSQL or Omnigent volumes as part of this validation flow.

## Logs

Inspect the Omnigent service with `docker compose logs omnigent`. Add `--tail 200` or `-f` for a bounded recent view or live stream:

```bash
docker compose logs --tail 200 omnigent
```

On-demand hosts are not Compose services. Their operator-facing lifecycle belongs in Workflow Detail and bridge diagnostics. Docker logs are a bounded troubleshooting fallback for the exact deterministic container, not the durable evidence source.

## Health Checks

Check MoonMind from the host with:

```bash
curl -fsS http://localhost:7000/healthz
```

Check Omnigent from the host with:

```bash
curl -fsS http://localhost:8000/health
```

Both commands should return successfully before treating the combined stack as ready for operator validation.

Application health does not by itself prove an execution host is ready. A Codex run additionally requires profile readiness, lease acquisition, credential preflight, exact host registration, `codex-native` capability, bridge reachability, and session readiness.

## Omnigent First Admin Setup

On first startup, open Omnigent at `http://localhost:8000` and create the first admin account in the web UI. The Omnigent service logs should explain when no admin exists:

```bash
docker compose logs omnigent
```

The account state persists in PostgreSQL and Omnigent's local account artifacts persist in the `omnigent-data` volume. Restarting or recreating containers should not reset the first-admin flow while those volumes are retained. If sign-in state looks inconsistent, inspect the retained database and `omnigent-data` volume before deleting data.

## Manual Validation

After startup, validate the combined stack in this order:

1. Open MoonMind at `http://localhost:7000` and confirm the dashboard loads.
2. Run `curl -fsS http://localhost:7000/healthz`.
3. Open Omnigent at `http://localhost:8000` and create or sign in as the first admin account.
4. Run `curl -fsS http://localhost:8000/health`.
5. Run `docker compose logs omnigent` and confirm there are no repeating startup failures.
6. If validating an on-demand host, launch it through a MoonMind workflow and verify the lifecycle and cleanup evidence in [Workflow-Requested On-Demand Hosts](#workflow-requested-on-demand-hosts); do not create an equivalent container manually.
7. If producing credentialed release evidence, run the versioned live matrix in [Credentialed Live Conformance](#credentialed-live-conformance) with immutable images and an operator-provisioned action adapter.

## Normal Rollback

Normal rollback should restore the operator's intended MoonMind-only or reduced-stack topology without deleting data:

1. Stop the combined Compose stack.

   ```bash
   docker compose down
   ```

2. Restore MoonMind's host port mapping to the operator's previous value when the environment must return to an earlier host URL.
3. Remove optional profiles from `COMPOSE_PROFILES` or disable them in the deployment policy.
4. Start MoonMind again.

   ```bash
   docker compose up -d
   ```

5. Confirm MoonMind health on the restored host port.

Normal rollback preserves PostgreSQL, MoonMind, and Omnigent volumes. It also preserves the Codex and Claude OAuth volumes. It is safe to repeat while investigating startup issues.

Before disabling a workflow-requested on-demand host path, drain or terminate active host leases through MoonMind lifecycle controls. Do not use `docker compose down` as proof that on-demand containers have been reconciled because they are worker-created, not Compose-owned.

Rolling back to a legacy runtime default changes **future admission only**. It
never rewrites an active or historical execution, never substitutes a different
profile, host mode, policy, or session for a request, and never releases Provider
Profile capacity before credential consumers stop and cleanup completes. The
supervisor rollback mode is the one control for restoring a prior default; a
legacy path's retirement class only says whether it still admits new work. See
`moonmind/omnigent/session_supervisor_rollback.py` and [Omnigent Module Architecture §5](OmnigentModuleArchitecture.md#5-retained-duplicate-architecture-and-its-retirement-owners).

The legacy image variables (`OMNIGENT_HOST_IMAGE_REF`, `OMNIGENT_HOST_IMAGE`,
`OMNIGENT_HOST_IMAGE_TAG`, `OMNIGENT_OPENCODE_HOST_IMAGE_REF`,
`OMNIGENT_PI_HOST_IMAGE_REF`) each carry a retirement row. A deprecated value is
honored with a startup warning naming its replacement; after removal, startup is
rejected rather than silently ignoring it. A blank value or the default an older
`.env-template` shipped counts as unset, so a copied `.env` upgrades without an
edit. The OpenCode variable is deprecated; no Host Class launches it. The three
`OMNIGENT_HOST_IMAGE*` variables are deprecated too: `.env-template` no longer
sets them, the API's Compose environment forwards only a value the deployment
supplies, and they are removed one release after their deprecation.

## Optional Destructive Cleanup

Database and volume cleanup is optional, destructive, and separate from normal rollback. Perform it only when the operator has confirmed the data is disposable or has a tested backup.

Examples include:

```bash
docker compose down -v
docker volume rm <postgres-volume-name>
docker volume rm <omnigent-data-volume-name>
```

These commands can permanently delete MoonMind workflow state, Omnigent account state, and Omnigent application data. Explicit removal of an OAuth volume also destroys its enrolled credential state and requires a new login ceremony. Destructive cleanup is not required to roll back a failed stack or host startup.

The on-demand host janitor removes only deterministic lease-owned containers and their Omnigent state volumes. It never treats the canonical OAuth volume, PostgreSQL, `omnigent-data`, or unrelated Docker resources as disposable run state.

## Troubleshooting

### GHCR Authentication

If image pulls from GitHub Container Registry fail, confirm the operator has access to the required image and has logged Docker in to GHCR when the image is private:

```bash
docker login ghcr.io
docker compose pull
```

Do not paste access tokens into issue comments, logs, documentation, or workflow parameters. Use Docker's credential store or an operator-managed secret boundary.

When a digest-pinned reference fails, confirm the digest exists for the expected repository and architecture. Do not replace it with `latest` during a conformance run; use a deliberate compatible digest or classify the image evidence as failed.

### Existing PostgreSQL Volumes

Existing PostgreSQL volumes can retain older schemas, databases, users, and initialization state. Use the explicit validation sequence in [Existing-Volume Validation Startup](#existing-volume-validation-startup) to separate `postgres`, `omnigent-db-init`, and `api` / `omnigent` failures. Do not use `docker compose down -v` as a first response; it deletes data.

### Port Conflicts

If `http://localhost:7000` or `http://localhost:8000` does not respond, inspect the running containers and host listeners:

```bash
docker compose ps
```

On Linux and macOS, `lsof -i :7000` or `lsof -i :8000` can identify a conflicting process. Resolve the conflict by stopping the other process or changing the host port intentionally in an operator override.

### Trusted Omnigent Origins

If Omnigent chat or upload actions report a forbidden origin, confirm that the browser URL exactly matches `OMNIGENT_ACCOUNTS_BASE_URL` or one of the comma-separated origins in `OMNIGENT_WS_ALLOWED_ORIGINS`. Restart the Omnigent service after changing those settings.

### Omnigent Login: Single-User, Accounts, and OIDC

The combined local stack defaults to Omnigent's single-user posture with no Omnigent login. To require a login, set `OMNIGENT_AUTH_ENABLED=1`: Omnigent then uses built-in accounts (create the first admin in the Omnigent web UI) or, when `OMNIGENT_OIDC_ISSUER` is set, an external OIDC provider. With login enabled, MoonMind reaches the server only with a configured `OMNIGENT_API_TOKEN`; without one, MoonMind cannot create the default Omnigent Agent Profile.

OIDC is a future or operator-provided configuration path for this combined stack documentation. If sign-in behavior looks inconsistent, confirm whether the running environment is single-user, built-in accounts, or explicit OIDC before resetting credentials or deleting volumes.

### Profile Lease Waits

A Codex host can wait even when Docker and Omnigent are healthy because the selected OAuth Provider Profile permits one active consumer globally. Inspect Workflow Detail for `profile_lease_wait`, the current holder purpose, cooldown state, and cleanup evidence. Do not start another host against the same OAuth volume.

### Credential Preflight Failures

For `CODEX_OAUTH_*` failures, verify the profile is connected and launch-ready through MoonMind Settings and resolves the canonical credential mount and generation. Reconnect through the OAuth Session flow after active consumers are drained. Do not inspect, copy, or archive credential files as troubleshooting evidence, or replace the volume name in workflow JSON or Docker arguments.

### Host Registration or Harness Failures

An expected host must register exactly once and advertise `codex-native`. Check the selected image, `/home/app` working directory, host token, Omnigent endpoint, network, and bounded host logs. A different online host is not an acceptable substitute.

### On-Demand Cleanup Failures

A failed cleanup should appear as `host_cleanup=failed`, `leaseReleased=false`, and `janitorRequired=true`. Run the supported janitor/reconciliation operation for the exact profile or lease. Manual Docker removal may eliminate the container but does not repair durable host/provider lease state.

## Workflow-Requested On-Demand Hosts

An on-demand host is created by the MoonMind worker after `executionProfileRef` is validated and the shared Provider Profile lease and durable host lease are acquired. It is not declared as a per-run Compose service and must not be pre-created by an operator.

The production contract uses:

- a deterministic `mm-omnigent-host-*` container name;
- labels for profile, provider lease, host lease, credential generation, and expiry;
- the selected OAuth volume at its runtime home (`/home/app/.codex` or `/home/app/.claude`);
- a separate lease-owned Omnigent state volume at `/home/app/.omnigent`;
- a policy-resolved workflow workspace at `/workspaces/run`;
- read-only Skill and tool projections;
- UID/GID `1000:1000`, `/home/app`, a read-only root, and bounded temporary storage;
- the configured MoonMind/Omnigent network and separate host-registration credential.

Validate an on-demand run through durable product evidence:

1. Select an enabled, connected Codex or Claude OAuth Provider Profile in MoonMind.
2. Start an Omnigent-backed workflow that requires the on-demand host mode.
3. In Workflow Detail, verify profile resolution, profile lease, host binding, host lease, container start, credential preflight, exact host registration, harness readiness, bridge authentication, session creation, event/resource harvest, host cleanup, and Provider Profile release.
4. After terminal cleanup, verify replay remains available even though the host is gone.
5. Confirm that only the lease-owned container and Omnigent state volume were removed and that the OAuth volume remains.

A Docker-level bounded inspection may support troubleshooting:

```bash
docker ps -a --filter label=moonmind.kind=omnigent-oauth-host
docker volume ls
```

Do not treat a manually launched lookalike container as valid. It lacks durable binding, profile authorization, host-lease identity, and cleanup ownership.

## Capacity, Workspace, and Policy Validation

Before enabling on-demand hosts in a deployment, validate:

- the worker can reach the intended Docker daemon;
- policy-selected bind sources are visible to that daemon;
- canonical `WorkspaceLocator` authority is resolved before absolute paths are produced;
- machine capacity and runtime CPU, memory, process, timeout, and temporary-storage limits are enforceable;
- the selected network provides required service reachability;
- any claimed restricted-egress posture is enforced by a network, proxy, or firewall boundary rather than inferred from a Docker network name;
- image/tag or complete image-reference overrides resolve to an available compatible stock host image;
- required Skill/tool projections and optional GitHub capabilities pass their preflight;
- logs, diagnostics, output manifests, artifact handoff, and cleanup evidence remain bounded and redacted.

A deployment that cannot realize the selected policy must fail before host assignment. It must not fall back to another host, a different credential, a broader network, a writable root, or an arbitrary workspace path.

## Rollback by Host Mode

Use the rollback matching the active host mode:

| Mode | Non-destructive rollback |
| --- | --- |
| On-demand host | Disable selection through the controlling policy/profile gate, drain active leases, and run supported janitor reconciliation |
| Direct Codex compatibility path | Use its feature gate only after in-flight compatibility runs are drained |

Rollback never requires deleting the OAuth volume, PostgreSQL, `omnigent-data`, or artifact data. Restore a mode only after its profile, image, network, workspace, and cleanup preconditions are again valid.

## Migrating From Static Hosts

Releases no longer provide the static-connected host profiles `omnigent-host`,
`omnigent-host-codex`, and `omnigent-host-claude`. Compose silently ignores an
unknown profile, and removing a service stops its container mid-work, so the
deployment controller refuses the update at `release-configuration` while
`COMPOSE_PROFILES` (controller environment, else the deployment env file) names
one of them or a container of a retired static service is still running. Its
message names the profile, source, and container. To migrate:

1. Let active static-connected runs finish, or cancel them. They cannot resume
   on an on-demand host, and a recorded static plan fails closed
   (`OMNIGENT_LAUNCH_POLICY_INCOMPATIBLE` or `OMNIGENT_STATIC_HOST_RETIRED`)
   rather than executing elsewhere.
2. Remove the three names from `COMPOSE_PROFILES`, stop any static host
   container that is still running, and run the update again.
3. Switch Agent Profiles or saved selections that pin
   `codex-static@1`, `claude-static@1`, or `opencode-static@1` to the matching
   on-demand policy, such as `codex-on-demand@1` or `claude-on-demand@1`. New
   admission refuses static policies instead of substituting one.

Nothing else is manual. `codex_auth_volume` and `claude_auth_volume` stay in
use: on-demand hosts mount the same enrolled credentials, so no new login is
needed. A retained OAuth host binding moves to its runtime's on-demand policy
the next time its Provider Profile is idle; a busy profile keeps its binding
until then. The old static state, artifact, and cache volumes (for example
`omnigent-host-state`) stay on the host until the operator deletes them
deliberately under [Optional Destructive Cleanup](#optional-destructive-cleanup).

## Credentialed Live Conformance

The embedded transport is removed and cannot be enabled or used as a rollback
path. Its retained history and diagnostic URLs are described in
[retained embedded transport history](EmbeddedHostAuthCompatibility.md).
Credentialed qualification below applies to supported stock proxy/host journeys;
repository fixtures alone do not establish external-provider support.

The repository-owned entrypoint is:

```bash
MOONMIND_OMNIGENT_ACTION_COMMAND=/path/to/live-action-adapter \
python tools/run_omnigent_live_conformance.py --mode all \
  --server-image ghcr.io/omnigent-ai/omnigent-server@sha256:<digest> \
  --host-image ghcr.io/omnigent-ai/omnigent-host@sha256:<digest>
```

Requirements:

- the Codex OAuth profile is already enrolled and launch-ready;
- server and host images are immutable complete references;
- `MOONMIND_OMNIGENT_ACTION_COMMAND` names an operator-provisioned adapter that performs real actions against the provider environment;
- the repository semantic action backend is not accepted as an implicit live default;
- every action returns durable `https` or run-output-scoped `file` evidence refs;
- referenced JSON uses the versioned action-evidence schema, identifies scenario and action, records `observed: true`, and repeats returned durable ids;
- the runner resolves and secret-scans every evidence document and rejects missing, malformed, mismatched, opaque, or bare-boolean evidence.

The runner uses the isolated `moonmind-test-omnigent-live` Compose project. It always attempts cleanup and evidence scanning, including after failed startup or failed journeys. Cleanup removes that project's containers and networks only and intentionally never passes `--volumes`, so enrolled OAuth and unrelated volumes survive.

`--mode browser` is the controlling release journey. It opens
`/workflows/new` in a headless browser, submits through the normal frontend
request path, and follows Workflow Detail through terminal harvest, cleanup,
and replay for every required release row. Published stock-image proxy compatibility,
on-demand lifecycle, and failure-path scenarios can be gated independently in
provider environments. A passed release matrix records exact images,
architecture, advertised capabilities, workflow/session/lease identities,
lifecycle ordering, evidence refs, and cleanup results. The rollout gate accepts
only a schema-valid release manifest for the deployed commit with immutable image
digests, all rows and authority fields present, and an unexpired `expiresAt`;
missing, expired, malformed, or mutable-image evidence fails closed.
