# Backend Test Selection Strategy

## Purpose

Keep pull request feedback useful and fast without silently losing coverage. Run the inexpensive safety net for backend changes, select specialized suites at the boundaries affected, and select broader coverage when classification is uncertain. Here, fail-open means **run more tests**, never accept failed or missing required execution.

The executable owners are `tools/select_test_suites.py`, `tests/conftest.py`, `tools/verify_test_shard_ownership.py`, and `.github/workflows/pytest-unit-tests.yml`. This document describes their responsibilities and the verification policy.

## Test Categories

Classification follows resources started by a test, not simply the module it imports.

| Category | Marker | Boundary |
| --- | --- | --- |
| Fast unit | `unit_fast` | Pure Python logic with no Docker, network, external process, or Temporal test server. |
| Slow unit | `slow` | Expensive unit tests, selected on full runs and relevant direct changes rather than the default fast path. |
| Component | `component` | In-process API/router/service wiring, TestClient, and dependency overrides. |
| Temporal boundary | `temporal_boundary` | Real test-server/worker/replay behavior, signals, updates, queries, serialized payloads, and Activity boundaries. |
| Reliability journey | `reliability_journey` | Hermetic production orchestration, scripted external counterparts, and real recovery/artifact boundaries. |
| Hermetic integration CI | `integration` and `integration_ci` | Disposable Compose-backed local dependencies, without external credentials. |
| Provider verification | `provider_verification` and provider markers | Live external-provider checks in explicitly credentialed environments, outside required credential-free PR CI. |

`pyproject.toml` owns marker registration. `tests/conftest.py` owns classification for existing tests. Unit ownership precedence is `slow > temporal_boundary > component > unit_fast`. The ownership verifier collects all of `tests/` and fails any node no CI job runs, whatever its directory or markers. Live provider, GPU and operator-owned deployment tests declare their external resource and are exempt only when their file is listed in `OPERATOR_RUN_SUITES` with the gate that runs it. Host-side controller and credential-free exact-artifact tests retain their existing executable runners outside the Compose pytest service.

Reliability tests are excluded from the general Compose integration corpus so the same journeys are not executed twice under different names.

## Selector Contract

`tools/select_test_suites.py` consumes changed paths and emits `true` or `false` for each suite in its `OUTPUT_KEYS`. `integration_matrix` lists selected lanes. `backend_matrix` and `installed_matrix` list physical Actions rows. The integration aggregate is the OR of its four lane decisions. The installed matrix runs the three browser journeys and the controller host tests. Hermetic tests start independently of image preparation. Empty matrices are intentional only when their job is unselected. `ci-required` independently validates every boolean and the exact row inventory, including all four reliability partitions, before accepting native aggregate results. Malformed/missing outputs, omitted or duplicate rows and selector failures are rejected.

### Shared Changed-File Helper

`tools/ci/compute_changed_files.sh` owns event-aware base/head resolution for selection, deployment validation, and generated-contract detection. `select-test-suites` runs it once and derives both suite selection and the `generated_contracts` output from the same list. It fetches exact commits as needed from a shallow checkout and emits a two-dot tree diff. PR and merge-group checks compare their event base and head. A main release compares the last published revision with the candidate, including earlier pushes that have yet to publish. Unavailable history, first pushes, schedules, and manual runs take the conservative unknown-change path.

### Backend Detection

Backend source, tests, tooling, migrations, and sensitive generated contracts select the fast-unit safety net. Markdown under `docs/`, `AGENTS.md`, and `README.md` selects no suite: no test asserts on documentation wording. A generated reference under `docs/` is drift-checked with its generator or inputs and on full runs. Sensitive, mixed, unknown, and full-run changes keep their existing suite decisions. Cheap preflight policy checks run in every source/full verification. The release writer checks source evidence separately from installed-image qualification. Full ownership collection runs for changed collection inputs as described below.

Frontend selection is independent. Generated API-client changes require static validation. UI source selects static checks and Chromium. Browser tests, styles, configuration, and dependency changes can also require Firefox. Full/unknown paths select full frontend coverage.

### Import-Derived Selection

A changed Python file selects every shard that collects a test importing it. The selector parses `tests/` with the standard library and gives each test the shard owning its directory in `tools/verify_test_shard_ownership.py`, plus unit-slow for files in `tools/ci/slow-test-paths.txt`. Any changed path under `tests/`, data included, selects its directory's shard.

Imports are direct: statements, relative imports and literal `importlib.import_module()` names, with their parent packages. Support modules under `tests/` pass on their importers' shards and a conftest reaches every test below it. Production and test modules do not: through production imports 656 of 829 modules would select every shard, and through test imports the modules selecting every primary suite rise from 80 to 212. A deleted module still selects the tests naming it, and an unparsable test counts as importing everything.

Only changes with a Python path build the index (several seconds); documentation and frontend changes skip it. In unit-fast, `tests/unit/tools/test_select_test_suites_imports.py` fails when a test's direct import of a repository module would not select the test's shard.

Tables keep only what imports cannot reveal: Compose, Dockerfiles, scripts, migrations, data and generated API contracts; layers reached through the application or Temporal worker (routers, services, workflows, activities, adapters and payload schemas); and cross-layer gates such as the Omnigent contract, exact artifact and journey lanes. A module a test imports needs no row.

### Backend Matrix Ownership And Failure Propagation

`backend-matrix` instantiates only selected unit-fast, api-component, temporal-boundary, and reliability rows. Reliability selection always emits all four partitions with their existing bounds. A unit-only selection creates one runner instead of seven. The matrix job is skipped when no primary backend suite is selected; it does not create placeholder success rows. Existing suite-specific setup and test guards remain as defense in depth.

Native `strategy.fail-fast` is enabled outside scheduled diagnostics. It can cancel siblings inside this matrix after a failure. It does not cancel unrelated frontend, integration, image, or migration jobs. Scheduled diagnostics keep collecting sibling outcomes within their execution bounds. Superseded-run cancellation remains a separate existing Actions concurrency behavior.

Fast rows retain their suite-specific xdist execution. Unit-fast and Temporal use per-file distribution, while API/component uses per-test distribution. Reliability runs serial pytest within each isolated runner, using its own Compose project, network, database, Temporal, and object-store state. Do not combine matrix fan-out with a new unbounded inner worker pool or shared mutable fixture stack.

The workflow initializes only submodules a selected job needs: unit-fast initializes MoonSpec and Omnigent fixtures and API/component initializes Omnigent, so the projection job is not the only submodule consumer.

### Selective Ownership Preflight

Policy scans and MoonSpec projection remain unconditional in the existing parallel preflight job. `ownership_full` selects the unchanged real verifier for tests (including fixtures, conftests, markers, plugins and duration data), collection/reporting tools, dependencies, workflow/selector changes, unknown or malformed inputs, and full release, scheduled or manual runs. Documentation and production-only changes that select no hermetic lane do not rerun collection. The selector's tested input map is the authority; new collection inputs must extend it.

A selected verification still collects real pytest nodes, proves exactly one logical owner, and invokes the installed pytest-split plugin for all four partitions to prove completeness and disjointness. No replicated partition algorithm or cached assertion substitutes for that proof. The verifier's failure remains a preflight failure.

### Execution Budgets

The workflow is the authority for effective limits. Each row has a simple
bound sized from observed setup, testing, and bounded diagnostics/cleanup:

| Lane | Per-test timeout | Test-step bound | Job bound |
| --- | --- | --- | --- |
| Unit-fast | 60s (`--timeout 60`) | 20-minute native test step | 26-minute job |
| API/component | 120s (`--timeout 120`) | 12-minute native test step | 18-minute job |
| Temporal boundary | 120s (`--timeout 120`) | 12-minute native test step | 20-minute job |
| Ordinary reliability shard | 150s | 600-second shell deadline inside a 12-minute Actions step | 20-minute job |
| Scheduled reliability shard | 300s | 660-second shell deadline inside a 12-minute Actions step | 20-minute job |

Each invocation also sets a faulthandler stack-dump threshold below its
terminating per-test timeout (`-o faulthandler_timeout=`: 45s unit-fast,
90s API/component and Temporal, 120s ordinary and 270s scheduled
reliability). The dump only writes every thread's stack into the teed log,
including from xdist workers; pytest-timeout still terminates the test.
The `faulthandler_timeout = 300` in `pyproject.toml` is the local default only.

Host integration and reliability deadlines use `tools/gnu_timeout.sh` to select
and report an installed GNU timeout (`gnutimeout`, `timeout`, or `gtimeout`).
This preserves cooperative SIGINT teardown and the kill grace on hosts whose
default timeout is uutils; no system-wide utility replacement is needed.

The reliability dependency-start step (Compose pull, `up --wait` and address
inspection) has a 5-minute native step bound; the 180-second readiness wait
alone does not bound the pull. The reliability shell deadline sends SIGINT
so pytest tears down owned stacks and writes its JUnit report, then
escalates to SIGKILL after a 30-second grace that still ends inside the
native step bound. Every row records its test command's exit status, and the
evidence summary reports the termination as a cooperative deadline stop
(124), a hard kill (137), an ordinary pytest exit, or unavailable when the
native step bound, cancellation or runner loss stopped the step first.

Job bounds leave six to eight minutes around each test step for setup,
2-minute summary/upload steps and, for reliability, Compose pull/up and bounded
cleanup. Passing full corpora can approach those steps on slower runners (unit
about fifteen minutes, API/component and Temporal over seven), and the heaviest
reliability partition holds ~500s of tests plus overhead, so the bounds are not
aspirational cutoffs to shorten. Job deadlines are hard ceilings: slow setup or
exhausted diagnostic caps can prevent final uploads. A justified slow test uses
the pytest-timeout per-test marker as a documented exception; global defaults
are never raised to fit the table.

Use the installed pytest timeout mechanism for stuck tests and native Actions step/job bounds for the outer process. Keep an existing shell deadline only where it provides a distinct useful bound. A cooperative session timeout and a diagnostic stack dump do not replace a hard process bound. No additional timeout framework, test retry loop, watchdog, or cancellation service is needed.

Pytest fail-fast (`--maxfail=1` on ordinary runs, omitted on schedules so
diagnostic collection continues) stops one invocation. Native matrix fail-fast stops its siblings.

### Reliability Sharding

The collected reliability universe is split into four groups through pytest-split:

```text
--splits 4 --group N --splitting-algorithm least_duration
```

`N` is 1 through 4. Every shard derives the same deterministic partition from the same checkout and collection inputs, and the ownership verifier checks the actual plugin collections for complete, disjoint coverage.

The credential-refresh journey uses generated gh/Git readers against controlled HTTPS, including lost acknowledgment and revoked issuance. Docker and GitHub App edges are substituted; live accounts and host-container lifecycle remain unverified.

The shards run without duration hints. Measured against observed per-test times, freshly refreshed hints shortened the slowest shard by under 20 seconds, while every reliability shard finished more than ten minutes before the run's slowest job, so hints could not shorten CI. The committed hints also went stale and balanced worse than none. Each shard still uploads a durations snapshot (exact node IDs with JUnit setup + call + teardown times); measure from those snapshots before reintroducing hints.

### Reliability Docker Fixture Layers

The reliability Compose dependency file uses registry images, and the corpus builds no case-specific images. Mutable release records, images under test, containers, volumes, queues, and workspaces remain case/shard-owned. A cached base must not make an intentionally removed case image appear restored. Cold execution must remain correct, and cleanup must not remove another case's resources or use global Docker prune.

### Logs And Diagnostic Evidence

The existing workflow streams combined pytest output through `tee`, captures the pytest exit code, and uses `tools/ci/write_backend_matrix_summary.py` with logs, actual JUnit reports, and timing artifacts. Extend that path rather than introducing another reporter.

Keep normal success evidence small: tested revision, suite/shard and attempt identity, real output, any JUnit report, and useful slow-case timings. Existing artifacts use finite retention and distinct shard/attempt names. Richer service diagnostics belong on the failure path where useful, from known test-owned locations with redaction. Do not collect whole environments, source trees, tokens, or unrelated host files.

The disposable Compose journeys retain redacted startup output in `var/artifacts/first-run-3938/<mode>/compose-startup-<phase>-<attempt>.log`. Each attempt keeps the first 5,000 lines and final 40 without overlap, with an explicit omission notice when middle lines are dropped. Retained lines carry UTC receipt timestamps, and the summary records phase, attempt, elapsed whole seconds, and the original Compose exit status. Receipt time describes arrival at the host recorder. The console prints the final 40 lines and summary; the workflow uploads these bounded logs for successful and failed journey rows. A logging failure fails the journey without retrying a successful Compose startup. After each ready startup the journey also writes `resource-footprint-<phase>.log`: the effective Compose services split into long-lived, one-shot init (`service_completed_successfully` dependencies), optional profiles, and profile services observed running on demand, plus `docker stats --no-stream` for the project's containers and `compose top` for the workflow host (`temporal-worker-core`, or its source-release name during upgrade). Its final `footprint phase=...` line totals containers, memory, and workflow-worker processes. An upgrade's `source` and `candidate` files compare the old release with the candidate on one runner. The fresh journey also writes `host-network-reach.json`: what a container on the Omnigent host network can open directly, through the bridge gateway, through the egress proxy, and on another host. An unavailable observation is recorded and never fails the journey.

Missing or partial JUnit is unavailable/incomplete evidence, never zero tests or a pass. Preserve the original failure through logging, report generation, and cleanup. Bound secondary operations separately so a hung log command cannot consume the rest of the job. Matrix cancellation is best effort for artifact collection, and a hard job kill or runner loss can prevent final uploads entirely.

Validate interruption with a real disposable subprocess through the production reporting path. Fabricating post-kill artifacts proves a parser can read them, not that a killed test leaves them. No new universal fault-injection framework or documentation-wording tests are required.

### Reproducible Before/After Comparison

Use existing CI evidence before commissioning another run. Compare complete passing runs with equivalent selected coverage on clean hosted runners, distinguishing queue delay, cold/warm caches, build/export/acquisition, collection, tests and cleanup, and report both longest-row latency and summed runner execution. Keep measured samples separate from estimates and overlapping gains, and do not count shifted pull time as savings. A failed/canceled partial corpus is not equivalent to a complete passing run.

Retiring an authorized obsolete capability is not equivalent coverage of the deleted mechanism; name the retired work and the retained replacement outcomes. A small improvement needs no monitoring service, timing baseline, or performance gate, and an evidence-backed no-change disposition is valid when an optimization would add more complexity than benefit.

### Hermetic Integration CI Selection

The integration selection has four lanes: the independent hermetic job and the installed fresh, upgrade and controller journeys. Controller selection runs the Settings browser journey and the host lifecycle, journal and recovery tests on separate runners against the same image. Each row owns its checkout, Compose project, artifacts and teardown. Matrix fail-fast and the wrapper's `--maxfail=1` apply outside schedules. Compose cleanup gets `MOONMIND_TEST_CLEANUP_TIMEOUT` seconds (default 120) plus a 10-second kill grace. The [CI workflow](../../.github/workflows/pytest-unit-tests.yml) bounds hermetic setup, proxy and scoped-egress checks, suite, cleanup and reports separately. Each row collects its own redacted outputs: the hermetic JUnit report, log and project diagnostics on every run, or failed journey logs, including journal transition evidence on `controller-host`. The hermetic row also prints a receipt timing digest to its log and step summary, which stay readable when artifact downloads fail. Runner loss, cancellation or excess overhead can prevent reporting.

Integration tests, their data and imported modules select hermetic; the journal-transition test selects controller-journey, other host-update tests both. Journey scripts select their journeys: the provider helper fresh and upgrade, the cutover and two-owner helpers upgrade, the shared runner, API checker and browser all three. Unknown changes, dependencies, Docker/Compose, shared boot, runtime, auth and configuration, migrations, generated OpenAPI and its transport, Omnigent contracts and single-user impact paths (settings, secrets, presets, worker binding, machine authority, credential conversion, `tests/unit/single_user/`) select all four. Mixed changes union their lanes; the changed-file helper lists rename sources and deleted paths, so removal does not erase an owner.

- Existing Compose journeys exercise fresh installation, account-era upgrade and controller Operations through the API and built dashboard, without a seeded person or live provider credential. The eligible upgrade requires publication; PostgreSQL separately covers protected refusal. Workspace settings, global presets, schedules and executions retain their data through instance consumers without no-op plugins. Unsupported personal data refuses unchanged. Presets retain explicit inputs across restart and upgrade. Controller checks cover submission, errors/logs, reconnect after API replacement and retry without a Docker daemon. Failed or unobserved checks fail their lane.
- Fresh and upgraded candidates also admit immediate scratch work with deployment-default selections. A test-only worker controls only the external provider: it advertises one fixed supported model, then computes a deterministic report in the real admitted host, with normal attestation and membership checks. Production owners save the report, archive the workspace and clean up the host. The operator API downloads the report before and after the saved workspace is removed. This proves composed application integration, not native model-turn execution or external free-model availability. Lost-acknowledgment redelivery must retain one execution and consistent compute evidence.
- `./tools/first_run_journey_3938.sh --two-owners` rehearses the upgrade that gives resources owners. Set `MOONMIND_IMAGE` to the candidate. It removes its own project's leftover volumes, saves synthetic work on the last release without owners, updates it in place, and requires the same ids, bindings and output bytes and a new launch of the original schedule. `tools/two_owner_journey_api.py` then lets a request name its owner with the `moonmind-journey-owner` cookie, which a browser journey can set too. It refuses to start outside a `moonmind-test` project. It adds two people, not one, because the operator reads every run while login is off. The API returns to its normal command before the ordinary journey runs. Sign-in, account removal and host isolation stay unproven. `tests/integration/test_two_owner_journey.py` runs the same checks without Compose, against the real API, PostgreSQL and Temporal.
- Each deployment uses a disposable worktree, project-specific runtime volumes/networks and scoped teardown.
- `ci-required` checks the selected hermetic and installed-job results independently.

The candidate waits for a ready default profile before admission, redelivery and cancellation. Upgrade submits through authenticated controller WSGI admission. Pull refusal preserves workers and operator access. After Compose apply, a process gate delays API startup while the observer loses acknowledgment. A new observer resumes the installed checkpoint once; redelivery preserves operation and container identities. Opening the gate runs normal startup and healthchecks. Retained work remains readable; a fresh journey follows. Production ingress remains separately unverified.

`upgrade-recovery.json` retains observations; `routing-cutover-diagnostics.json` retains original errors and redacted logs. Reads share 30 seconds; helpers receive one stack dump after 120 seconds.

The hermetic PostgreSQL journey adds 12,000 tombstones to startup, admission and retention. Inputs contain service-produced bytes. One-item sweep pages release locks, checked with `NOWAIT`. JUnit's `retained_scale` records cardinality, query count, full query plans and runtime; assertions bound indexed work without latency thresholds.

`tools/test_integration.sh` builds its test image unless `MOONMIND_PYTHON_TEST_IMAGE` supplies an already loadable image. It writes `artifacts/integration-ci/` on the host, also when it runs Compose from a temporary checkout copy, and exits with pytest's status. CI sets `MOONMIND_INTEGRATION_FAIL_FAST` and a 25-minute `MOONMIND_INTEGRATION_TIMEOUT`. The deadline covers Compose startup, pytest and storage restart verification together, interrupts with SIGINT to preserve the report, then exits 124 (137 after the 30-second kill grace). Installed rows restore the shared immutable application candidate instead of rebuilding it. The default worker count follows available CPU and memory through `tools/test_worker_count.py`; `MOONMIND_INTEGRATION_WORKERS` accepts a positive integer override. File-level distribution keeps file-owned resources together. This host-side path is not a reason to expose Docker to a managed agent.

The shared conftest's crash-recovery override depends on pytest-xdist 3.8.0's
private `LoadScopeScheduling` state behind the public scheduler hook. It retains
the original failed-test report, drops completed files from requeueing, and
supplies a replacement worker's required next item before execution. The latter
matches [the upstream pytest-xdist fix](https://github.com/pytest-dev/pytest-xdist/pull/1328).
`tests/unit/workflows/temporal/test_pytest_worker_crash_recovery.py` is the slow,
real-subprocess compatibility coverage, including a replacement facing queued
single-test files. Crash readiness (real operation and ownership receipt) has
a separate 10-second setup bound before the 3-second fatal test-body timeout.
Child test timers exclude fixture setup; a 40-second outer deadline bounds
the full subprocess, including startup, setup, and recovery.
When updating the declared xdist dependency, run these cases against the native
scheduler; remove the override once a released version
preserves the failed exit, runs each survivor once, and finishes those cases.
The timeout hook separately retains pytest-timeout 2.4.0's fatal callback and
cleans only SDK time-skipping and local dev-server children directly owned by
that worker. CLI cleanup recognizes `server start-dev` for both SDK-cached and
caller-supplied executable paths, while retaining the direct-parent boundary.
On Linux, cleanup rechecks each child's ownership and invocation after opening
a stable process handle, force-stops it like the SDK's normal shutdown, and
waits at most two seconds total for exit without reaping SDK-owned children.
This avoids leaving a CLI draining after its worker exits; an unconfirmed exit
is reported without replacing the original timeout failure.
Real subprocess cases retain an independent control server through fatal
timeouts and debugger suppression. Image builds cache the time-skipping server
that tests start and the SDK-selected dev server, retrying HTTP 429/5xx
downloads after 30 and 60 seconds before preserving the final error. The
time-skipping server stays on v1.40.0 because 1.41.0 never delivers workflow
updates to the worker; return it to the SDK default once a newer release does. Cached-startup coverage disables download egress.
Neither mechanism fixes the test behind the original worker failure.

Deployment and both disposable Compose test stacks run the same artifact S3
server (`TEMPORAL_ARTIFACT_S3_IMAGE`, default `pgsty/silo:latest`), so artifact
integration tests and the default first-run journey exercise the installed
server's S3 and root-credential interface. The test stack's `artifact-source`
service pins a MinIO community image only as a disposable storage-cutover
source; the controller's [storage cutover](../Steps/DockerComposeUpdateSystem.md#106-recreate-services)
must preserve stored artifact bytes.

### Omnigent Conformance Selection

The selector owns the Omnigent path and runner-input inventory. Selected conformance consumes evidence from the owning layers instead of rerunning those suites under another name. `ci-required` enforces the selected result. Live-provider qualification stays distinct from deterministic credential-free conformance.

## Full Backend Path

Unknown or unavailable changes, empty change input, schedules, manual runs, and shared CI/dependency/runner/selector/global-test changes select full verification. The full path uses the same exclusive owners:

```text
unit-fast + unit-slow + api-component + temporal-boundary
+ reliability-journey through four shards + integration-ci
```

Full execution does not switch fast-unit into a broad wrapper that duplicates specialized suites. Exact-artifact, conformance, frontend, and generated-contract selection continues through their existing policy. An optimization must not silently move required recovery behavior out of PR coverage.

## Required Check Model

`ci-required` is the stable, always-running result aggregator. It performs no checkout, dependency setup, or repository execution. It checks the existing policy, projection, ownership, selected backend, frontend, generated-contract, and other workflow dependencies and reports their unsuccessful outcomes.

For primary backend execution it consumes the matrix aggregate result, not the last matrix row's output. Failed, timed-out, canceled, or unexpectedly skipped selected work cannot pass. Explicit selector nonselection is allowed but is not execution evidence. A matrix with no selected Python work must not conceal an unsuccessful selector.

`preflight-policy` owns repository policy checks, the MoonSpec projection drift gate and, when selected, the shard-ownership verifier that protects complete, disjoint ownership. Test rows do not rescan the repository or test documentation phrasing.

Branch protection requires `ci-required` and the standalone `migration-gate`. During app publication, the clean-database migration check can skip a known change limited to documentation or dashboard assets since the last qualified image. Other changes and unavailable comparisons run the gate.

Required evidence must correspond to the current merge candidate. Use the existing merge-group path where available, or keep the PR up to date with main before merging. A green run from a different base does not prove that concurrent migrations compose correctly.

## Main, Manual, And Scheduled Runs

The existing test workflow owns hermetic integration for these events. Scheduled diagnostics disable matrix fail-fast but retain bounds. No second scheduled reporter or standalone duplicate integration workflow is required. Credentialed provider checks run only where that access is explicitly available and authorized.

## Local Commands

For a focused selector change inside a managed workflow:

```bash
moonmind container python-tests tests/unit/tools/test_select_test_suites.py
```

Outside a managed workflow:

```bash
./tools/test_unit.sh --python-only tests/unit/tools/test_select_test_suites.py
```

The same entrypoints accept other targeted paths or node IDs. Broader suites normally run in GitHub Actions. For a justified host-side integration reproduction, use `./tools/test_integration.sh` and its disposable services. Managed agents do not run nested Docker or acquire a deployment socket to reproduce CI.

To reproduce a reliability partition in an already prepared, disposable host/CI test environment, use its recorded pytest command with `--splits 4 --group N --splitting-algorithm least_duration`. Service addresses, networks, and fixture prerequisites must match that isolated environment, not the installed deployment. The workflow contains the exact suite commands, marker expressions, and environment setup.

`python tools/verify_test_shard_ownership.py` checks the whole `tests/` tree in its supported environment. These are not broad local prerequisites to every PR.

The source-destroying checkpoint-resume journey still exercises durable capture/restore and idempotent recovery. It does not by itself prove the entire Temporal-to-managed-runtime journey. Use the appropriate owning integration boundary rather than treating one helper test as complete product verification.

## Maintaining The Selector

Keep path rules and their focused behavior tests together. Use conservative selection when uncertain. Selector changes require full CI because incorrect classification can silently omit tests.

During an authorized architecture removal, update obsolete test ownership, fixture setup, and duration hints with the retired code. Preserve real coverage of supported default journeys, data integrity, and the active-work transition. Do not preserve every historical class or versioning parameter solely because an older issue listed it. Explain moved/retired coverage briefly in the PR instead of building a permanent registry or approval mechanism.

### Source, Image And Evidence Ownership

Each release runs the fresh-install dashboard journey, exact-image checks and host recovery against its new manifest. Upgrade and controller journeys use the cumulative diff from the last qualified default release when both amd64 images have the same installed dependency layers, runtime configuration and attested builder bases. Dashboard changes, shared or unknown inputs, and missing image or source evidence select all installed journeys.

The release builds both architectures while it selects applicable source suites and credits [verified pre-merge evidence](PreCommitWorkflow.md). Installed checks exercise the assembled manifest. Host recovery also waits for its prepared runtimes. Publication requires successful selected checks and evidence for that image. One timing report covers all phases.

PR application-image consumers restore one shared OCI archive through `release_image_fixture.py`, verify its immutable manifest and check its source label; forks need no publication permission. Release consumers pull the supplied manifest directly. Recovery preparation overlaps source tests and app construction; server/host targets share one graph. Its job-local registry storage, already compressed and layer-deduplicated, is served read-only to host recovery without an export, load or re-push. Checks bind blobs, file tree, image IDs, source/gitlink and run/attempt before any pull. Host replacement and interrupted-step recovery run separately from app/API/worker/browser probes, against that same candidate.

The deterministic conformance reporter consumes exact owner receipts and the actual collection manifest. It checks complete node coverage, owner identity, outcomes and source/run/attempt before reporting; it retains strict owner-log secret scans, named credential fixtures and the pending production-shaped case. Docker recovery remains separately required on the installed image. Missing, corrupt, canceled, interrupted, stale or skipped-required evidence fails reuse. Failed-job reruns reuse successful owners from the same immutable run, retaining the producer's attempt in the artifact directory even for a single download; a latest failed receipt never falls back to an older pass. Full verification checks the complete collected source universe. The standalone runner executes the source layers for local diagnosis. Different Python environments remain explicit: host source checks use Python 3.12 and the test-runtime image uses the Dockerfile's Python version.

The slow lane consumes paths from real ownership collection. When collection inputs are unchanged, the checked-in inventory is its fallback. Unit-test changes select the slow owner too, so adding a marker cannot silently omit a new slow case. The narrow native-chat test-only exception is shadow-checked against collected ownership and static helper consumers; missing/new/shared inputs broaden verification, and a changed consumer owner rejects an outdated exception. Scheduled full coverage exercises the complete suite.

SQLite optimization shares only a closed, empty schema file; each test copies it and owns fresh engines, sessions and artifacts. PostgreSQL shares only the worker's server: migration and control-plane tests receive fresh databases, including subprocess DDL. Destructive cluster/process tests retain dedicated ownership. Policy clocks can advance decision intervals, while real pipe draining, process termination, Activity timeouts and replay witnesses remain.

### Timing And Cache Evidence

Before pytest, the owning job records its interpreter, resolved packages, runtime inputs, declaration hashes and arguments. Reuse requires exact agreement with that manifest and current dependency declarations. It trusts the same-run producer; installed-image qualification still executes against its candidate. PID ownership protects nested probes. Receipts retain exact nodes, subtest outcomes, phases, collection time and workers; Vitest retains assertions. Hosted timing artifacts distinguish queue, runner usage and step costs, with unfinished or unavailable observations explicit.

The dependency-input archive keys platform, resolved bases and dependency/tool inputs, verifies the restored image label, and owns runtime caching. Cache misses read common release layers. Source/README edits do not reinstall dependencies, and cache hits still run tests. PR app/recovery builds read release caches; first automatic main attempts own recovery-cache export. Release builds own platform layer caches and omit package-manager mount export. Actions artifact digests bind owner logs. Timing comparisons follow [Reproducible Before/After Comparison](#reproducible-beforeafter-comparison).
