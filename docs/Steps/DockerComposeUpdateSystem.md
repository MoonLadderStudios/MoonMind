# Docker Compose Deployment Update System

**Document Class:** Canonical declarative
**Viewpoint:** Module Architecture View
**Owner:** MoonMind Engineering
**Authority:** One portable deployment controller, in-place Compose updates, and recoverable local deployment state.

Related: [Agent Instructions](../../AGENTS.md), [Temporal Architecture](../Temporal/TemporalArchitecture.md), [Provider Profiles](../Security/ProviderProfiles.md), [Secrets System](../Security/SecretsSystem.md).

## 1. Purpose

`docker compose up -d` starts MoonMind and its deployment controller together; `docker compose down` stops both, retaining deployment state and data volumes. `./tools/update-moonmind.sh` deploys MoonMind for the first time, starts a stopped installation, or updates a running one. It does not require a healthy API or worker. Existing configuration and data retain their authority; a stopped stack is not treated as a new empty installation. The normal operation is image pull followed by changed-service recreation, with useful local progress and an honest result.

```text
resolve and verify target -> persist deployment intent
-> pull required images -> run required initialization/migrations
-> compose up changed services -> verify and record result
```

Image acquisition needed to resolve or inspect the target happens before persisting that target.

The steady state is one installed Compose fleet per instance, not blue/green candidate and retained fleets. A bounded interruption during recreation is an accepted tradeoff. Independent deployments remain independent and need no shared release state or central coordinator.

## 2. Summary

One portable controller serves the host entrypoint and Settings Operations. It owns image resolution, the per-stack lock, local durable state, Compose mutation, verification, and bounded recovery. Docker/Compose and local job files keep host repair independent of the API, Temporal, provider manager, and application artifact service. Temporal and the UI submit or observe; neither runs another update algorithm.

## 3. Terminology

**Stack target:** The deployment-owned Compose project, files, paths, and settings the controller may operate. Observable defaults are resolved from the installation; explicit overrides are kept.

**Target image:** The requested allowlisted MoonMind tag or digest. A tag is a selector; the controller resolves and records the concrete image that will run.

**Controller:** The `controller` service in the MoonMind Compose project. It keeps durable state and a deployment-owned bearer secret, has a direct Docker socket mount, and is reachable by trusted clients through the private `moonmind-controller` network alias. Its loopback host port is allocated by Docker unless `MOONMIND_CONTROLLER_HOST_PORT` is explicitly set. Startup derives paths and project identity from Docker's actual mounts and labels, not the invoking shell. Root-created startup metadata is assigned to the checkout owner so the ordinary host command remains usable; the bearer stays owner-readable only. It adopts an older standalone installation only after verifying its state bind and obtaining the shared stack lock; active old deployment work is not interrupted.

Application updates exclude the controller, refuse an explicit selection of it, and reject dependencies that would recreate it indirectly; an all-services target recorded by an older controller drops it instead of refusing the update. An operation-scoped handoff (§11.2) replaces it under the same Compose project/service and durable journal, and rollback to an application whose updater lacks these protections keeps the current controller. Retired service containers are removed only after verifying their exact project and ordinary Compose-service ownership; configured services, the controller, lifecycle helpers, one-off jobs and volumes are never removed by that cleanup.

**Update record:** The local durable request, observed progress, attempts, and result for one operation. It survives application and controller restarts and distinguishes requested from confirmed state.

## 4. Non-goals

Default updates need no hidden switches or manual version alignment. There is no multi-user role system, arbitrary shell or Docker UI, zero-downtime deployment platform, permanent old-version fleets, or per-release re-admission of every schedule. No compatibility fingerprint based on SHA, patch, or major/minor equality. No separate implementations for host and workflow callers.

## 5. Core invariants

- Only the authorized operator and trusted deployment infrastructure can mutate an allowlisted stack. Agent workspaces do not gain Docker access.
- Exactly one controller mutates a stack at a time. An unreadable Docker daemon or lost acknowledgment does not prove that another updater is absent.
- Desired state, operation logs, and original errors remain readable locally without a healthy API, application database, object store, or LLM. Application artifacts and UI projections are secondary copies.
- Data volumes, saved work, histories, explicit configuration, and access protections survive updates. Cleanup does not delete the only recoverable copy.
- Image identities establish integrity and provenance. Interface behavior, schema support, and actual replay requirements establish compatibility.
- Success requires observed installation and verification. Pending, failed, and unavailable checks stay distinguishable, and secondary reporting or cleanup failures do not erase a confirmed primary result.

## 6. Settings → Operations UX

The Operations surface is at `/settings/operations`. The operator chooses the target MoonMind image, sees that services may restart, and starts an update. There are no separate controller images, worker versions, routing modes, or per-harness image pins to choose.

The page shows the selected target, installed state, current action, original failure, and log references. Changed-service recreation is the default; force recreation is an explicit maintenance option, and destructive cleanup is not part of an update. Detailed output stays outside workflow history, and the page has no promotion or fleet-management concepts. An unavailable observer is not a failed controller, and an installed image is not necessarily a verified product. The application may be unavailable while it is updated, so the host command and local record, not the dashboard, are the recovery path.

## 7. API contract

The public Operations entrypoints are:

```text
POST /api/v1/operations/deployment/update
GET  /api/v1/operations/deployment/stacks/moonmind
GET  /api/v1/operations/deployment/image-targets?stack=moonmind
POST /api/v1/operations/deployment/operations/{operationId}/retry
```

A submission identifies the stack and target image, plus supported maintenance options. The API submits or observes the same controller operation the host uses, and its response identifies that operation and its actual state. An API or workflow timeout is neither permission to launch another updater nor evidence that the operation failed.

Each caller names its own controller operation identity: `ui-<requestId>` from Settings Operations, `host-<submission>` from the host entrypoint, `wf-…` from a workflow's durable identity. A lost acknowledgment is resolved by reading that identity and resubmitting the same identity only if the controller never recorded it. The dashboard sends one `requestId` per update intent and resends it after an unanswered or server-error submission. A duplicate request for the target the stack is already applying reattaches to the running operation; a changed target is new intent and is refused, naming the owning operation, until that operation ends.

Stack state lists controller operations beside read-only workflow-backed history. Retry starts a fresh bounded attempt, retaining prior errors. Responses carry `operationId`, `owner` (`controller`), and status; missing or unrecognized status is `UNKNOWN`. Controller unavailable, credential rejected, busy, and refused remain distinct errors; none starts another updater.

The API reaches the controller over the private `deployment-controller-network` using the bearer secret in the read-only deployment state mount (`deploy/state/controller`). Only the API (read-only) and the deployment-control worker see that state; the agent runtime sees an empty view, and the secret never reaches the browser.

Compose startup initializes and preserves the controller secret and installation identity before serving requests. Without a controller, Settings Operations returns `deployment_controller_not_installed` (HTTP 503) and the host repair route `./tools/update-moonmind.sh`. Submitters require `/v1/healthz` capabilities `active-journal-transition` and `request-identity`: without request identity, a new `latest` update could return an earlier success without pulling. The API returns `deployment_controller_refresh_required` and the same repair route for an incompatible controller. Only the host entrypoint and deployment-control worker refresh it; the worker does so before submission. API submission needs neither Temporal nor the worker.

The workflow's deployment observer heartbeats while reading its registry and observing the controller. A 60-second heartbeat timeout detects a replaced observer independently of the longer release budget, and its retry reattaches with the same operation identity, reading the recorded result without repeating deployment.

## 8. Executable tool contract

`deployment.update_compose_stack` is the typed privileged operation; its executable definition and API schema own the field-level contract. Inputs resolve against deployment-owned policy and an allowlisted image target, and it accepts no arbitrary commands, paths, repositories, or privileged runtime settings. The tool only submits and observes the controller operation under the workflow's durable identity, and fails like the API without one (§7).

## 9. Desired state storage

The controller uses the deployment-state directory and its image env overlay, JSON metadata, lock, and operation files. Mounted boundaries are a read-only host project at `/workspace/host_project` and narrowly writable state at `/workspace/deployment_state` where configured.

The access preflight preserves `.env`, Compose overrides, project identity, credentials, bindings, networks, and ingress settings. Retiring an omitted, empty, or `disabled` `AUTH_PROVIDER` default is safe; active predecessor login modes require a separately verified migration. Only controller-owned image/operation fields change, written safely so interruptions preserve recoverable intent.

Persist selected concrete images and the operation identity before recreating services. A pulled image alone is not an installed release.

The default host update (`tools/update-moonmind.sh`) pulls `<image-repository>:latest` once and installs what it currently names, without Git-derived selection, source-revision checks, ancestor fallback, or waiting for a build. New code reaches `latest` after image qualification. The resolved digest keeps services on the same artifact within the operation; an explicit operator target is never silently substituted.

The installed Omnigent server/host selection belongs to the same deployment owner. Future managed launches resolve it from installed deployment intent, and historical attempt records retain the actual image and session that executed them.

## 10. Execution lifecycle

### 10.1 Validate request

The controller resolves the project, settings, and target through trusted deployment inputs and checks authorization, repository/path allowlists, and Compose validity. Observable values are derived rather than treated as missing flags.

A broken application health check is diagnostic input, not a prerequisite, because the controller may be repairing exactly that. Access and storage boundaries are preserved before mutation.

### 10.2 Acquire deployment lock

Host and UI submissions share one per-stack kernel lock, never inferred from a PID or timestamp. A submission takes it before recording intent, so a second request reattaches to the open operation or is refused without a record. Controller update and restore check open work and recreate the controller only under it; the restored controller's restart recovery waits, bounded, for restore to release the stack. Separate deployment projects have independent locks.

Staging/apply failures retry automatically up to the bounded per-group attempt budget, so a transient failure ends in `failed` or a later `succeeded` instead of staying open. Restart recovery reconciles before applying: only the newest open operation per stack survives, and an open operation older than a confirmed installation for the same stack is superseded rather than replayed over confirmed intent. Resubmitting the same operation identity, including after a lost response, observes that operation's terminal result instead of repeating it. Any other request is new work even when its image is already installed: `latest` names whatever was published last, so each update to it pulls again.

### 10.3 Capture before state

The controller records enough observed configuration, selected services, concrete images, and progress to reconcile the operation, kept small and redacted. Missing observations are explicit unknowns, not permission to invent ownership or discard saved state.

### 10.4 Pull images and check runner integrity

The controller verifies the concrete artifact being executed and runs independently of the services it replaces; a lost launch acknowledgment is resolved by checking the owned process/container before another launch.

Host image-selection failures retain redacted Docker diagnostics and stop before recording a release submission. A read-only filesystem or exhausted disk is reported as a Docker storage failure with host/data-disk space recovery guidance, not an uncaught traceback or a claim that a release job was created. On Docker Desktop, recovery means freeing backing host space before restarting Desktop; resetting its data disk is not part of updater recovery.

### 10.5 Persist desired image

The selected deployment intent is persisted before recreation (section 9).

### 10.6 Recreate services

Normal service replacement uses the equivalent of:

```bash
docker compose pull --policy always
docker compose up -d --pull never --no-build
```

The controller saves the selected image's base Compose configuration before
staging dependencies or changing storage. Helpers and retries reuse that image
and configuration, preventing checkouts from bypassing release
migrations. New updates resolve `latest` afresh. Deployment settings, overrides
and custom bases retain authority. A release dropping a static host profile
still named in `COMPOSE_PROFILES`, or still running, is refused
([migration](../Omnigent/CombinedStackValidationAndRollback.md#migrating-from-static-hosts)). Routine updates avoid teardown, forced
recreation and pruning; proxy services remain outside the main pass.

**Artifact storage cutover.** Silo defaults to `latest`, honoring
`TEMPORAL_ARTIFACT_S3_IMAGE`. On a changed `/data` volume, storage preparation
stops API/worker writers, sweepers, project one-offs and the public source, and
the source image opens its retained volume privately, fencing application and
presigned writes. Incomplete multipart uploads refuse cutover and remain
resumable. Copying to `artifact-data` preserves keys, metadata, tags and bucket
policies/CORS/lifecycle settings; sixteen concurrent object transfers share a
four-hour budget, plus fifteen minutes for isolation, qualification and
recovery. An older controller hands off before fencing clients.

Private `deploy/state/storage-transfers/` receipts retain provenance, stop
intent, private server identities and SHA-256 verifications; successful peers
checkpoint even when a transfer fails. Retry reuses bytes only when both stores'
ETag, last-modified time, size, metadata and tags match recorded observations;
older receipts or incomplete identities require fresh hashing. Inventories and
read/write/multipart/presigned probes precede activation, and mismatches refuse
it, leaving source objects and `minio-data` recoverable. Before handing rollback
to an older controller, the helper copies new objects back; neither direction
prunes retained bytes. Intent precedes Docker calls, and recovery reconciles
lost acknowledgements and resumes consumers, leaving one-offs stopped. Preserve
volumes and receipts until installed-inventory completeness, operator-path
reads/writes and rollback are verified; use this transition instead of
unchecked image/mount replacement. Versioned/locked buckets and nonstandard
mounts need separate qualification. Qualification never escalates privilege, so
restore custom IAM before retrying denied credentials.

Dependency and `init-db`/schema gates precede dependent services. Failed migration preserves errors and data, and legacy conversion refuses unreadable evidence while preserving access guards over retained history. Old Manifest releases use the [retirement upgrade procedure](../Temporal/WorkflowTypeCatalogAndLifecycle.md#112-moonmindmanifestingest-lifecycle-retired).

**Active journals and recovery.** Controller and helper discover
`moonmind.journal-consumer: "true"`; other explicit values exclude the service,
and unlabeled releases fall back to service names and the
`agent_runtime`/`artifacts` fleets until upgrades and rollbacks to them are
retired. Installed helper images and target recovery services are recorded
separately. After storage qualification, the helper fences every consumer,
including one-offs, and compacts chunks for retained JSONL readers; references
and locators commit atomically, and original chunks survive until commit.
Unavailable storage or consumer observations prevent recreation. Workers
receive stop signals directly, so a `TEMPORAL_WORKER_COMMAND` override must
forward signals and await drain. Interrupted Activities retain recovery owners
and budgets; completed effects are not repeated.

Renames require all target consumers and surviving installed consumers selected
together, prepared by label-aware helpers. Before installation, handoff requires
a topology-capable controller; rollback to an older controller waits until
installation is confirmed. The labeled core and agent-runtime services are
journal consumers; core keeps the artifacts fleet marker so pre-label readers
still recognize it, and its fencing pauses workflow, LLM and integrations with a
six-minute drain allowance. Helpers refuse label-only consumers when their
controller lacks topology support.

Partial apply fences consumers again and retry recompacts new chunks. Exhausted
retries restore target and surviving former consumers, leaving removed names and
stopped one-offs stopped, with recovery failures beside the original error.

Once detached apply confirms installation, readiness has a fifteen-minute
budget measured from that checkpoint, including controller restarts. An early
`unhealthy` observation does not trigger another apply. Exhaustion records
`partially_verified` while retaining installation. Readiness precedes routing
cutover and operator-access checks.

### 10.7 Verify desired state

The controller observes installed services and concrete images, required health, ordinary workflow dispatch, and the operator access path; a running container does not prove that work can execute or that the dashboard serves the intended release. A run-to-completion service (such as `init-db`) passes when it exited 0; any other non-running service fails.

Startup checks replacement admission before guarded conversion. Incomplete remote ingress keeps retained access. The controller records the disposition and original error type as `single-user-conversion`; refused, deferred or unreported conversion leaves the installed image `partially_verified`. Observer replacement resumes verification from the installation checkpoint.

Unavailable optional integrations are reported separately; mandatory verification is never converted to success.

### 10.8 Migrate the singular Omnigent release

An ordinary MoonMind update also checks the configured Omnigent server and required host image channels (image/tag inputs in the operator `.env` or worker environment) for newly published artifacts. Mutable tags resolve to concrete digests, and the installed release advances when a suitable new image exists for a configured channel; channels without configured inputs keep their recorded refs. A running server container that already carries the candidate outside the release (for example after a plain `docker compose up` rendered the mutable tag) is adopted rather than converged back, because it may already have migrated the Omnigent database forward.

Selected digests are recorded under the deployment lock before the main Compose pass renders them, so that pass installs a server that accepts the current schema. After the fleet verifies, migration finishes that selection without resolving channels again: it recreates the server, waits until the recorded images resolve (qualifying the OpenCode pair when installed), and requires the running server to carry the recorded digest before persisting the resolved state, so a candidate that fails verification never becomes the release fresh attempts bind. The API and workers are not recreated, because image resolution reads the installed record and Host Class selection the resolved state, not refs inherited at process start. Migration needs no API database, policy, schedule, or catalog service, so it can repair a stack whose application is down. An explicit operator digest pin in `.env` stays in effect until changed. If a recorded candidate later fails verification, the desired state stays recorded with no automatic rollback; recovery is an explicit rerun or rollback.

The standalone controller delegates selection and migration to `deployment_release --omnigent-select` and `--omnigent-migrate` in bounded Compose one-offs from the selected MoonMind image, holding the deployment lock and giving them its own Docker transport so repair does not need the target project's proxy. The main Compose pass layers the operator `.env`, release-owned `.env.deploy`, and controller image overlay in that order. A selection failure leaves the fleet untouched; a migration failure keeps the confirmed installation and records the original error as failed verification.

**Interrupted agent steps.** Updates do not drain or checkpoint. An agent step interrupted by a replaced host fails with host loss. Once its old host is confirmed stopped (or fenced for the host janitor), only that step gets a new Step Execution under the same workflow and logical step, within its remaining execution ceiling, from the latest verified saved workspace or its admitted inputs with that limitation recorded. Completed steps and confirmed publication effects are not repeated, because every attempt publishes under the logical step's identity, and cancellation starts no successor. A successor is admitted afresh like a schedule occurrence (below), a merge-automation resolver child from its own frozen inputs and within its recorded repository authority, never with changed Harness, Provider Profile, model and effort, launch or capture policy, source, repository route, or publication intent; a refused admission keeps the interrupted attempt's plan, whose launch-time checks report an image that can no longer launch.

**Policies and schedules.** Neither migration nor the API cuts policy or profile versions, re-plans recurring schedules, or fences completion on policy images for an image update: admission binds the installed images to each fresh attempt. Schedules consume the release rather than gate it: each occurrence compiles its frozen inputs against the installed host and server, falling back to its stored plan when that compile is refused ([Temporal Scheduling](../Temporal/TemporalScheduling.md#57-target-resolution)). A bootstrap-owned policy version keeps its recorded images as its image family; bootstrap versions it only for a resource-default migration or a move to another image family.

### 10.9 Capture after state

Confirmed installed images, observations, and unresolved work are recorded beside the original request, and the local record stays usable if publishing an application artifact fails.

### 10.10 Release lock and report result

The primary result is persisted before secondary cleanup, and ownership is released safely. Original and later errors stay distinct. A cleanup failure does not hide a successful installation or make missing mandatory verification look passed.

### 10.11 Bind-mounted checkouts: a host `git pull` alone is not a deployment

A development bind mount can change files without restarting imported code, so affected processes are recreated through the same owner. Actual startup provenance is recorded for diagnosis but is not a runtime admission or compatibility gate.

Windows binds use Desktop's `/run/desktop/mnt/host/<drive>`, while WSL keeps `/mnt/<drive>`. Bootstrap rejects missing sources and removes stopped controllers with stale network IDs before `up`. No-pull refresh bounds startup, stops owned process groups, and reconciles before reporting timeout; uncertainty prevents retry. Windows refresh preserves image, endpoint identity and TLS trust in a Linux helper: private networking for default refresh, Docker’s bridge for explicit endpoints. Cold startup allows unbounded removal/download time; Compose readiness times out after 30 seconds.

## 11. Updater runner execution model

### 11.1 Privileged deployment-control worker

The deployment-control worker only submits to and observes the controller and is not the recovery path: without a controller a workflow caller gets `deployment_controller_not_installed`, unretried, and the host entrypoint installs one. Privileged Docker operations stay in trusted deployment infrastructure and cannot be supplied by agent-authored code.

### 11.2 Standalone controller project

The controller's restart policy, durable state, and Docker access preserve ownership, target, progress, deadline, and budget across target-project shutdown. Restart resumes unfinished work under the stack lock after earlier one-offs exit, and a one-off flushes its receipt or original error before exiting.

The host command uses the installed controller's endpoint and project. `--compose-project` overrides the project, and unrecorded targets use Compose's name. The command verifies that the checkout and the recorded mount identify the same directory, then submits the mount path for the project and its `.env`. This preserves path casing inside the Linux controller. Target-less submissions use bootstrap/`.env` files and overrides, omitting Docker transport services. The bundled Wollomatic socket-proxy passes BuildKit upgrades and stdin half-close through, and the controller's own socket access survives proxy recreation. `MOONMIND_DEPLOYMENT_CONTROLLER_NETWORK` overrides its private network.

**Installation.** When no controller secret exists, or bootstrap left a secret but no reachable endpoint, operation record, or container, the host entrypoint installs the controller with `deploy/controller/bootstrap.py` from the selected release's application image (no separate controller image is published) and submits through it. A still-active legacy writer defers the controller; a controller from the retired shell installer is frozen while its state is checked and, only when idle, killed before it can accept more work, keeping its volume and secret. `--dry-run` installs nothing.

**Refresh.** The default host command refreshes an idle controller from the selected release before submission. It extracts the stdlib bootstrap from the staged target, falling back to an observed installed application image when a rollback target lacks that lifecycle. Bootstrap runs in a temporary trusted image container with the Docker socket and writable controller state on the private controller network, so root-owned records and locks stay readable without host privilege changes; it needs no healthy API or worker and leaves the host checkout, Compose project, mounts, network, and credentials in place. If the identity file is lost, bootstrap first recovers it from the Compose installation without replacing the controller. Replacement holds the stack lock; a capable controller with open work keeps ownership, and an explicitly selected controller, endpoint, or secret keeps its release choice.

**Handoff.** Storage transfer precedes handoff. The managed controller's `controller-handoff` one-off replaces it, releases its lock, and the replacement resumes after the one-off exits. Only that operation may be open; each attempt group hands off once. Older controllers enter through `--omnigent-select`. Missing `active-journal-transition` or `unversioned-routing-cutover` capabilities refuse mutation and direct the operator to `./tools/update-moonmind.sh`.

Handoff shares one monotonic deadline within the caller's 300-second allowance, reserving recovery time. On failure, owned process groups are stopped and reaped before recovery reconciles known candidates, including created replacements, and restores the saved configuration; a new replacement must not have restarted, and a restored one must keep a stable identity, restart count, start time and healthy state. Receipts retain the original failure and distinguish verified restoration from failed or unverified recovery. An available controller can continue applying, including targets predating handoff.

**Repair after failure.** A failed default host or deployment-control submission also tries `bootstrap.py ensure --prefer-requested` under the same lock and open-operation refusal; only a confirmed change (`refreshed: true`) earns a Retry.

### 11.3 Runner image policy

The controller runs trusted deployment-owned code from a verified artifact; maintenance inputs do not bypass image allowlists or grant an agent Docker access.

### 11.4 Execution availability and automatic recovery

Workers poll ordinary task queues: no Worker Versioning, promotion canary, startup routing repair, or cohort restoration supervisor.

An installation still routed by a Temporal Worker Deployment crosses once: after `up`, before confirming the operation, the selected image's cutover one-off retires identified release canaries, preserves other pinned executions, and makes ordinary workers current once every routed queue has a live ordinary poller. Unavailable Temporal or a missing poller is retried briefly within the operation, because a terminal operation is not resumed; older-image workers or a persistent failure leave it pending and the operation `partially_verified`. Each run rereads routing, so a lost controller resumes the same operation. After a `completed` receipt, routing never changes again. Once routing is cleared (`completed`, or `attention` with pinned work left to report), images whose versioned workers would re-promote themselves are refused.

Ordinary process restart belongs to Docker/Compose. Replay-sensitive changes need compatible replay or a controlled migration, because removing versioning does not make old histories safe to replay on new code.

Leftover legacy updater jobs and `mm-candidate-`/`mm-retained-` cohort resources (`deployment_maintenance.py`) keep their evidence and any active-work recovery path. An old image-owned controller is not relaunched, because it would recreate the removed architecture, and an unidentified or still-serving cohort is not deleted automatically. An unresolved ownership or data risk stays visible for operator action.

A provider-manager fault is diagnosed as its own fault and does not block installing its fix. Maintenance can expose incomplete operations but does not promote images or overwrite target intent.

## 12. Verification model

### 12.1 Compose-level verification

Compose preserves deployment-owned settings, bindings, networks and mounts. Disposable journeys keep overrides inside their checkout so controller helpers receive the same files. Verification observes actual service readiness and conversion.

Observation distinguishes the controller's own one-off container from ordinary services, and all observation and cleanup is scoped to the owned project, with no global prune or broad name-prefix deletion.

### 12.2 Application-level verification

Origins follow Compose settings; wildcard bindings verify loopback.
Use `--operator-url` for LAN or VPN verification without changing bindings.

Verification requests the protected settings catalog, preserving TLS and ingress authentication; login redirects and public health cannot pass. A managed controller probes host loopback from an unprivileged host-network container. This never proves an external route or supplies identity headers or sessions. Missing credentials or unreachable networks remain incomplete verification; pre-update application health never gates repair.

CI qualifies a candidate implementation; deployment observations identify the artifact actually installed. Updates do not run full CI or paid-provider qualification.

CI exercises this boundary in `controller-journey` (the controller Operations first-run journey and the `tests/integration/host_update/` suites: controller lifecycle, journal transition, refresh, handoff, and disposable-stack repair with the application absent) and in `tests/integration/reliability/test_interrupted_step_replacement_journey.py`, run by the reliability shards and, on the pinned Omnigent images, the `omnigent-exact-artifact` recovery row: an update interrupts one agent step and only that step reruns on the new host image. None of these proves automatic bootstrap through an older API binary.

### 12.3 Verification failure rule

Results distinguish `SUCCEEDED`, `FAILED`, and `PARTIALLY_VERIFIED` where supported; missing mandatory evidence never becomes `SUCCEEDED`, and the failed check, original error, confirmed progress, and recovery entrypoint stay visible.

## 13. Security and policy model

A single admitted operator does not mean an unprotected application. Operator admission, deployment-capability boundaries, trusted ingress, image/path allowlists, and separation between privileged deployment infrastructure and agent runtimes all apply, without human role management. Credentials resolve through deployment/secret ownership; command output and state summaries are redacted, and tokens, cookies, environment dumps, and personal configuration stay out of Git, command arguments, and ordinary artifacts. An update request does not authorize unrelated production mutation.

## 14. Audit and artifacts

Local operation files retain the target, images, identity, timestamps, progress, full redacted attempt errors, bounds, and outcome. Host and UI summaries keep the final failure cause visible ahead of Compose progress, including for older records. Losing the UI does not erase the local record; missing metadata is not reconstructed as success.

## 15. Failure and rollback semantics

Unsafe input and unauthorized mutation stop before they occur. Transient failures are reconciled and retried under one operation-level deadline and bounded retry policy that restarts do not reset; uncertain Docker effects are checked before retrying. Cancellation stops further mutation while keeping recoverable state. Exhaustion is not a permanent ban: a new authorized retry reconciles current state and starts a new recorded operation after the previous writer stops, preserving prior errors and target intent. Full-workflow retries are not nested around the controller, which already owns recovery.

Rollback is an authorized update to a previous allowed image through the same controller, with actual schema/data/history compatibility checked. It does not silently downgrade a database or erase saved work, and there is no separate rollback engine. A saved old image is provenance, not proof that every reverse migration is safe.

## 16. Interaction with workflow execution

Workflow submission is one optional way to request the update, and deployment recovery never depends on a provider-capacity lease, singleton workflow, or workflow dispatch that may be what is being repaired. Queued work and schedule identity survive recreation; missed schedule ticks are not replayed as an unbounded burst, publication intent is not rewritten, and a saved checkpoint is not replaced with an empty retry.
