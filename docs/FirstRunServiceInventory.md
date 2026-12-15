# First-Run Service Inventory

This is the operational counterpart of the conceptual [architecture overview in the
README](../README.md#architecture). The README describes the main components
and their roles; this document lists every service declared in the
canonical `docker-compose.yaml`, its published ports and Compose profiles, and
whether it is steady-state, init/one-shot, optional, or worker-created
on-demand. Optional, init, one-shot, and on-demand containers are not part of
the default steady-state stack.

**Document Class:** Canonical declarative
**Audience:** First-run operators validating what `docker compose up -d` starts
**Authority:** Derived from the canonical `docker-compose.yaml` with
non-sensitive default configuration. On any conflict, the Compose file wins.
**Related Docs:** [README Quick Start](../README.md#quick-start),
[Combined Stack Validation and Rollback](Omnigent/CombinedStackValidationAndRollback.md),
[Repository Access and Workspace Design](RepositoryAccessAndWorkspaceDesign.md) (Status: Proposed)

## How to re-derive this inventory

Render the Compose file with non-sensitive test configuration and compare the
service names, ports, and profiles against the tables below:

```bash
docker compose config --quiet
docker compose ps
```

Images are pulled from their configured registries (GHCR by default); the
default path builds nothing locally. Production and credentialed conformance
may pin complete immutable `*_IMAGE_REF` digest references instead of mutable
tags (see [Combined Stack Validation and Rollback](Omnigent/CombinedStackValidationAndRollback.md)).

## Steady-state defaults

These services start with a plain `docker compose up -d` and restart with the
stack (`restart: unless-stopped`). The default footprint is 12 persistent
services: 11 application services and the deployment controller, which updates
replace through an external handoff rather than the ordinary recreation pass.

| Service | Published ports (host:container) | Role |
| --- | --- | --- |
| `controller` | `127.0.0.1:<MOONMIND_CONTROLLER_HOST_PORT>:8472` (Docker picks the host port when unset) | Deployment controller: applies updates and repairs the stack with its own Docker socket, independent of the application |
| `api` | `127.0.0.1:7000:8000` (via `MOONMIND_API_PUBLISH_HOST` / `MOONMIND_API_HOST_PORT`) | FastAPI control plane and dashboard backend |
| `postgres` | none | Relational persistence |
| `temporal` | `7233:7233` | Durable execution engine |
| `minio` | `9000:9000`, `9001:9001` (via `MINIO_API_PORT` / `MINIO_CONSOLE_PORT`) | S3-compatible artifact storage and console |
| `temporal-worker-core` | none | One process hosting orchestration, artifacts, LLM calls and integrations |
| `temporal-worker-sandbox` | none | Sandbox-execution worker |
| `temporal-worker-agent-runtime` | none | Agent-runtime supervision worker |
| `temporal-worker-deployment-control` | none | Deployment-control worker |
| `omnigent` | `8000:8000` (via `OMNIGENT_PORT`) | Omnigent server and UI |
| `docker-proxy` | none | Restricted system-Docker access for trusted MoonMind backend execution; the MoonMind image bundles Wollomatic socket-proxy and maps capability switches into its ACLs. Upgraded exec/attach and BuildKit sessions have no proxy deadline; operation owners enforce their budgets. Never exposed to managed sessions or Omnigent runners |
| `sandbox-egress-proxy` | none | Sandbox egress proxy boundary |

`temporal-worker-deployment-control` stays on although its work is infrequent.
Its queued activities (deployment update, stack diagnosis, deployment overview
and scheduled release maintenance) wait for a poller until they time out, so a
stopped worker strands them, and no other service can host the fleet without
gaining access it lacks (see [worker topology](Temporal/ActivityCatalogAndWorkerTopology.md#process-fleet-selection)).
The controller, not this worker, repairs an unhealthy stack.

On a disposable Docker/Compose host, `python3 tools/test_docker_proxy.py` checks
the effective proxy configuration, real API allow/deny and streaming behavior,
shortened idle timeouts, and controller repair using only `moonmind-test-*`
resources. The hermetic CI lane runs it before the broader integration suite.

## Init and one-shot dependencies

These services run to completion during startup or initialization
(`restart: "no"`) and are not part of the steady-state stack. Do not count
them as always-on containers.

| Service | Role |
| --- | --- |
| `temporal-namespace-init` | Temporal namespace setup |
| `omnigent-runtime-bootstrap` | Omnigent runtime bootstrap |
| `init-db` | MoonMind database initialization |
| `omnigent-db-init` | Omnigent database initialization |
| `omnigent-agent-init` | Omnigent agent registration |
| `omnigent-machine-client-init` | Machine identity hand-off to Omnigent; does nothing in the default single-user setup |
| `agent-workspaces-init` | Agent workspace directory setup |
| `codex-auth-init` | Codex credential-volume setup |
| `claude-auth-init` | Claude credential-volume setup |

## Optional profile-gated services

These services start only when their Compose profile is selected (via
`COMPOSE_PROFILES` or `--profile`). They are not defaults. Every update waits
for each rendered service to run or exit 0, so a profile adds only services
that stay up.

| Service | Profile | Published ports | Role |
| --- | --- | --- | --- |
| `temporal-ui` | `temporal-ui` | `8088:8080` (via `TEMPORAL_UI_HOST_PORT`) | Temporal web UI for operator inspection |
| `temporal-admin-tools` | `temporal-tools` | none | Long-running admin-tools shell for operator troubleshooting |

## Worker-created on-demand containers

Workflow-requested on-demand hosts (deterministic `mm-omnigent-host-*`
container names) are created by the MoonMind worker after durable lease
acquisition. They are not Compose services, must not be pre-created by an
operator, and are never evidence that the Compose stack is ready. Their
lifecycle and cleanup evidence belong in Workflow Detail and bridge
diagnostics (see [Combined Stack Validation and Rollback](Omnigent/CombinedStackValidationAndRollback.md)).

## Conceptual components versus operational services

The README architecture overview groups the API and dashboard, Temporal and
workers, Omnigent, storage, and Docker Compose. Several services in the tables
above can implement one component. Init, optional, and on-demand containers
are listed separately from the default stack.
