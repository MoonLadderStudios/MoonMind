# OpenCode Host and Shared Omnigent Runtime Image

**Document Class:** System / Operator Guide  
**Owners:** MoonMind Platform  
**Authority:** OpenCode runtime contract on the shared MoonMind Omnigent host image

## Related documents

- [`docs/Omnigent/README.md`](./README.md) — module entrypoint and contract owners
- [`docs/Omnigent/ContractOwnership.md`](./ContractOwnership.md) — per-file ownership map
- [`docs/Omnigent/SharedHostImage.md`](./SharedHostImage.md) — shared image, runtime packs, Host Classes, credential ownership
- [`docs/Omnigent/PrimaryRuntimeProviderStrategy.md`](./PrimaryRuntimeProviderStrategy.md)
- [`docs/Omnigent/OmnigentHarnessPlatformDesign.md`](./OmnigentHarnessPlatformDesign.md)
- [`docs/Omnigent/OmnigentHostOAuth.md`](./OmnigentHostOAuth.md)
- [`docs/Omnigent/ConformanceAndLiveSmoke.md`](./ConformanceAndLiveSmoke.md)
- [`docs/Security/ProviderProfiles.md`](../Security/ProviderProfiles.md)

## Advance organizer

OpenCode, Codex, and Claude Code use the shared MoonMind Omnigent image with separate Host Classes and credential authority. Each Host Class, Provider Profile, materializer, and exact-host attestation authorizes only its selected runtime; a shared image does not share OAuth homes, API keys, materializers, Host Classes, or support evidence.

## 1. Supported runtime

### Current supported implementation

Images install the newest OpenCode release the base's Omnigent native harness
accepts (2.0.x for Omnigent v0.22.0), so a base that widens that range moves
OpenCode forward on its own. New images use the v2 native harness. Previously
admitted immutable v1 hosts retain their own catalog helper, chosen from the
observed runtime and never as a fallback after a v2 failure; that path can
retire when no v1 host or session remains resumable. The staged `auth.json`
format remains an import input for the isolated v2 credential store, and the
original credential source is never rewritten or deleted.

OpenCode currently uses:

```text
opencode-native
+ generic-omnigent-host@1
+ none@1 (OpenCode Zen) or opencode-auth-json@1 (OpenCode Go)
+ omnigent-opencode@2
+ ghcr.io/moonladderstudios/omnigent-host-moonmind@sha256:<digest>
```

### Shared-image implementation

The shared image, its publication, its deployment configuration, and how
vendor CLI releases are chosen are owned by
[`SharedHostImage.md`](./SharedHostImage.md) §1 (the build itself is
`services/omnigent/moonmind-host/Dockerfile`). OpenCode-specific rules that
remain here: no workflow installs OpenCode dynamically, and the warm
plugin-SDK cache contract in §4. No Host Class launches the deprecated
`OMNIGENT_OPENCODE_HOST_IMAGE_REF` (§13).

## 2. Governing image rules

The generic shared-image rules are owned by
[`SharedHostImage.md`](./SharedHostImage.md) §1. The OpenCode-specific rules
that remain here: the image warms every dependency a supported runtime
installs on its own first start (today the OpenCode plugin SDK npm cache) and
proves it resolves offline; a shared image is an implementation artifact, not
a permission boundary — the selected immutable plan still controls which
harness, materializer, Provider Profile, model, and runtime pack are
authorized.

Image admission checks the selected digest's executable Omnigent version and
offline plugin-enabled OpenCode startup from the warm cache. Matching
build labels alone cannot make an image launch-ready. Release CI exercises
plugin-enabled OpenCode startup offline before publishing the shared manifest.

Registration observes the launched container as well as the exact upstream
host identity. An exited host produces `OMNIGENT_HOST_LAUNCH_FAILED` promptly;
only a runnable host may consume the bounded registration wait. The captured
startup log is published before later cleanup operations, so a cleanup outage
does not hide the primary failure. Container cleanup uses typed Docker
inspection and treats an absent container as already removed without probing
unrelated resource types through the Docker proxy. Cleanup and credential
release remain fenced by the durable lease owner.

## 3. Separate Host Classes share the image

OpenCode retains its own Host Class on the shared image. The class inventory
and the one-harness admission rule are owned by
[`SharedHostImage.md`](./SharedHostImage.md) §3; separate Host Classes
preserve independent support and rollout decisions.

Requests and recorded plans naming the removed `omnigent-opencode@1` fail closed
with `OMNIGENT_HOST_CLASS_UNAVAILABLE`. OpenCode runs the shared-image row
`omnigent-opencode@2`:

```yaml
hostClassId: omnigent-opencode
version: 2
imageRef: ghcr.io/moonladderstudios/omnigent-host-moonmind@sha256:...
omnigentBuildDigest: sha256:...
runtimePackRef: opencode-native-pack@1
declaredHarnessImplementations:
  - harnessId: opencode-native
    implementationRef: omnigent-harness-implementation:sha256:...
    runtimeDependencies:
      - name: opencode
integrationModes:
  - native-server
materializerRefs:
  - opencode-auth-json@1
  - none@1
features:
  workspaceBind: true
  readOnlyRoot: true
  restrictedEgress: true
  mountedSkills: true
  mountedTools: true
  git: true
  tmux: true
  bubblewrap: true
runtime:
  uid: 1000
  gid: 1000
  home: /home/app
```

The exact shared digest can be promoted for OpenCode without automatically qualifying Codex or Claude.

## 4. OpenCode runtime pack

OpenCode-specific startup and attestation behavior belongs in a trusted versioned runtime pack, not in the generic host lifecycle.

A representative descriptor is:

```yaml
schemaVersion: moonmind.omnigent-harness-runtime-pack.v1
ref: opencode-native-pack@1
harnessId: opencode-native
providerRuntimeId: opencode
binary:
  command: opencode
credentialMaterializers:
  - opencode-auth-json@1
  - none@1
forbiddenAmbientEnvironment:
  - OPENCODE_API_KEY
  - OPENCODE_AUTH_CONTENT
  - OPENCODE_CONFIG
  - OPENCODE_CONFIG_CONTENT
  - OPENAI_API_KEY
  - ANTHROPIC_API_KEY
hostModes:
  - on-demand
probes:
  version: opencode --version
  models: exact-host OpenCode model catalog helper
```

The runtime pack is deployment-owned. Workflows cannot author its commands, paths, environment, or materializer allowlist.

### OpenCode plugin SDK cache

OpenCode 2 uses directory plugins (`package.json` plus `server.js`) configured
under `plugins`. The Omnigent policy plugin is self-contained; SDK-backed
plugins use `@opencode/plugin`. The image warms that SDK closure and the
release smoke explicitly installs it offline into a fresh plugin directory,
starts an authenticated v2 server, and waits for the plugin's setup marker and
active `/api/plugin` status. A listening port, 401/404, or `/api/info` response
alone does not qualify the image. No workflow downloads dependencies from the
registry to overcome a missing image cache.

The contract is split across the image and the MoonMind entrypoint:

```text
image build:   npm install --cache /opt/moonmind/opencode-npm-cache  (warm)
               npm install --cache /opt/moonmind/opencode-npm-cache --offline  (prove)
               chown 1000:1000; label moonmind.opencode.plugin_npm_cache
host launch:   test -d /opt/moonmind/opencode-npm-cache || exit 78
               cp -a /opt/moonmind/opencode-npm-cache /home/app/.omnigent/moonmind/opencode-npm-cache
               write /home/app/.npmrc:
                 cache=/home/app/.omnigent/moonmind/opencode-npm-cache
                 prefer-offline=true
                 audit=false
                 fund=false
                 update-notifier=false
release CI:    services/omnigent/moonmind-host/verify-warm-plugin-cache.sh <digest>
               (SDK-backed v2 plugin becomes active with --network none)
```

npm reads `$HOME/.npmrc`, and `HOME` is one of the few variables Omnigent
forwards from the host to the OpenCode server, so no `npm_config_*` environment
crosses the host, runner, or server boundary. The seed is copied into the
run-owned state volume rather than the tmpfs home so the cache costs disk, not
the host's memory limit. A host image without the seed fails the launch with an
explicit message in the captured host log instead of degrading to the cold
registry install; a pinned `OMNIGENT_SHARED_HOST_IMAGE_REF` must name a digest
built with the warm cache.

### Provider checks and upgrades

Enrollment observes the selected image’s CLI version before discovery. Retained
v1 images stage the selected key in a disposable writable home and use
`opencode models --refresh`; this reports catalog availability, not verified
credentials. V2 launches a short-lived isolated server and reads `/api/model`,
returning only selected-provider model IDs. Raw catalog settings can contain
API keys and must never be stored as evidence. Catalog availability and
`/api/integration/<provider>/connect/key` do not prove that a key is valid:
the latter only stores it. Go and OpenRouter enrollment separately perform
the provider's authenticated, non-generation check (usage or key information).
Other registered API-key providers use v2's native integration key connection
and model discovery without a fabricated external verification endpoint. Their
keys are explicitly unverified, with authentication enforced when the provider
executes the request; catalog readiness is not account authentication. Rotation
resets that distinction, while a catalog refresh preserves verified evidence
for the same credential generation. A 401 from a provider check rejects the
credential; redirects, malformed responses,
WAF blocks, rate limits and transport failures leave verification unavailable,
not falsely valid or permanently invalid. The exact-host catalog observation
reuses the isolated probe without repeating enrollment's credential verdict.

Publication requires OpenCode v2. Bootstrap selects the v1 or v2 plugin smoke
from the actual immutable image's CLI version, so retained v1 images still
recover through the offline gate. An offline smoke pass does not prove that a
live provider-profile session can use its model, policy approval, streaming,
and cleanup. The per-session v2 database is separate from the source
authentication file, so original credential materializations and recorded
sessions stay intact.

## 5. Credential materializer: `opencode-auth-json@1`

The OpenCode Go API key remains a run-owned credential materialization.

The trusted boundary writes:

```text
target: /home/app/.local/share/opencode/auth.json
parent mode: 0700
file mode: 0600
owner: 1000:1000
payload: { "opencode-go": { "key": "<secret>", "type": "api" } }
source state: lease-owned Docker volume with generation evidence
host mount: read-only staging attachment
runtime behavior: copy into writable tmpfs home before OpenCode starts
cleanup: remove the run-owned credential volume
```

The materialization sequence is:

1. Acquire the selected Provider Profile lease.
2. Record the acquired credential generation in the fenced runtime binding.
3. Resolve only the `opencode_api_key` SecretRef role at the trusted Activity boundary.
4. Create the labeled run-owned credential volume.
5. Write the exact OpenCode credential shape through a trusted writer container over stdin.
6. Verify the provider key `opencode-go`.
7. Set owner-only modes and runtime ownership.
8. Mount the credential source read-only.
9. Stage it into OpenCode's writable runtime home.
10. Return only a secret-free materialization handle and cleanup authority.
11. Destroy the run-owned material during cleanup without resolving the secret again.
12. Release the Provider Profile lease last.

The runtime script rejects or clears conflicting ambient credentials:

```text
OPENCODE_API_KEY
OPENCODE_AUTH_CONTENT
OPENCODE_CONFIG
OPENCODE_CONFIG_CONTENT
OPENAI_API_KEY
ANTHROPIC_API_KEY
```

The raw key never enters an execution plan, runtime binding, Temporal history, Docker label, ordinary Docker environment variable, workspace, artifact, or cleanup handle.

OpenCode Zen Contributor Free uses `none@1`. It receives no secret role, no
credential attachment, and no API key. The OpenCode runtime wrapper is selected
from the `opencode-native` harness identity, so its startup does not depend on
an `auth.json` mount. A deployment-level `OPENCODE_API_KEY` belongs only to an
explicit `opencode-go` profile and must never be inherited by the Zen profile.

## 6. Shared-image credential isolation

Credential ownership is owned by [`SharedHostImage.md`](./SharedHostImage.md)
§4. The OpenCode-specific isolation proof that remains here — exact-host
conformance must prove, for the selected materializer class:

- `/home/app/.codex` is not mounted from a Codex Provider Profile
- Claude credential paths are not mounted
- no Codex or Claude API-key environment is inherited
- the selected runtime pack is `opencode-native-pack@1`
- the selected materializer is `opencode-auth-json@1` (keyed route) or
  `none@1` (credentialless `opencode-zen-free` route)
- only `opencode-native` is admitted by the selected Host Class
- the ambient credentials listed in §5 are absent from the credentialless
  `none@1` runtime, which also needs no `auth.json` attachment;
  `OPENCODE_API_KEY` configures only the separate keyed `opencode-go` profile
  and never rescues the credentialless attempt

The presence of the other binaries is not a support or authorization signal.

## 7. OpenCode Provider Profile

MoonMind auto-seeds this launch-ready default without a credential:

```yaml
profileId: opencode-zen-free
runtimeId: opencode
providerId: opencode
credentialSource: none
runtimeMaterializationMode: composite
secretRefs: {}
enabled: true
isDefault: true
authState: connected
defaultModel: opencode/muse-spark-1.3-contributor-free
defaultEffort: xhigh
```

The seed runs before the first bootstrap reconciliation. Startup validates the
model against the exact pinned host and publishes the same deployment evidence
required by key-backed profiles. An existing explicit operator disable remains
authoritative.

The seeded `defaultModel`/`defaultEffort` is a configured identity, not
eligibility evidence. It distinguishes the configured seed from the observed
exact-host catalog, the qualified runtime, the eligible pricing/privacy state,
and temporary availability:

- configured seed: the persisted `opencode-zen-free` profile and its default
  model/effort selection;
- observed catalog: the exact-host model list for the `opencode` route;
- qualified runtime: the pinned image, runtime pack, and `none@1`
  materializer admission;
- eligible pricing/privacy: the `free_model_eligibility` verdict from the
  exact catalog plus trusted pricing/data-use evidence
  (`SELECTION_POLICY_VERSION = free-model-selection.v1`), frozen with the
  admitted attempt;
- temporary availability: provider/host capacity is a wait state that never
  requalifies a model, revokes eligibility, or selects a paid fallback.

No live model availability, pricing, terms, or inference is implied by the
seeded name. When no free candidate is eligible, launches surface
`no_eligible_free_model` with separate availability, pricing, capability, and
privacy reasons through the normal Runtime/Profile UI with a clear reason and
an explicit valid alternative.

The seed declares `isDefault: true`, so it holds runtime-default authority for
`opencode` from first start rather than inheriting it only while it happens to
be the sole launch-ready profile. Two things release that authority, and nothing
else does:

- an explicit operator disable of `opencode-zen-free`, which removes it from the
  launch-ready set and hands the default to the next ranked profile; or
- an explicit default selection on another profile (the Settings
  `make_default` action).

Configuring `OPENCODE_API_KEY` is neither. Deployment enrollment of
`opencode-go-default` validates and enables that profile alongside the Zen
default without transferring runtime-default authority.

The rule is declared on every start, not only when the row is first written.
Startup seeding states `opencode-zen-free` as the runtime-default preference
whenever the profile is not operator-disabled, and
`normalize_runtime_default_profile` settles the single-default invariant from
there, so persisted rows that assign the default elsewhere without an operator
selection return it to the Zen profile on the next restart.

An explicit default selection is durable because it is persisted, not inferred.
The Settings `make_default` action and an explicit `isDefault` create or update
record `defaultSelectedByOperator` on the chosen profile, and the automatic
preference above never overrules a launchable profile that carries it. The
marker moves with the default, so at most one profile per runtime carries an
operator claim. Rows written before the marker existed carry `false`, because
nothing then distinguished an operator selection from an automatic transfer.

Every launch surface derives OpenCode eligibility from the runtime/provider
capability, not from the presence of a secret reference, so a credentialless
profile is advertised and selectable on the same terms as a key-backed one.

Deployment qualification is independent of runtime-default selection. MoonMind
publishes one exact signed entry for each launch-ready OpenCode materializer
class, so an explicitly selected Zen profile retains `none@1` evidence while an
OpenCode Go default retains separate `opencode-auth-json@1` evidence. Changing
the default does not invalidate another launch-ready class or transfer its
credential authority.

An optional OpenCode Go Provider Profile has the following effective shape:

```yaml
profileId: opencode-go-default
runtimeId: opencode
providerId: opencode-go
credentialSource: secret_ref
runtimeMaterializationMode: auth_json
secretRole: opencode_api_key
credentialGeneration: 1
maxParallelRuns: 1
queueWhenBusy: true
enabled: true
authState: connected
defaultModel: opencode-go/muse-spark-1.3-contributor
```

A user may enroll it through Settings with a write-only API-key field. A
deployment may also bootstrap it from `OPENCODE_API_KEY`. Reconciliation repairs
a missing, partially enrolled, or automatically disabled `opencode-go-default`
profile and rotates its stored credential when the configured key changes,
through the same pinned-runtime validation path. A successful rotation commits
the key, incremented credential generation, and catalog evidence together;
failed credential validation preserves the previous credential and evidence.
An unchanged key does not trigger rotation. Existing model, effort, tier policy,
and runtime-default selection remain authoritative, as do explicit user and
policy disables. Other Provider Profiles are not targets of this key rotation.

A nonblank deployment key is authoritative for this default profile; removing
the environment value leaves the enrolled credential intact. After editing
`.env`, recreate the API service with `docker compose up -d api` so its process
loads the changed environment. A container restart alone does not reload
`.env`. Startup reconciliation then applies the new key without requiring a
second update in Settings.

The raw key is never returned after submission.

## 8. Provider validation and model discovery

Validation uses the same pinned runtime and provider-specific materialization
behavior as production:

1. Acquire a temporary Provider Profile maintenance lease.
2. Select `none@1` for `opencode` or materialize the proposed key through `opencode-auth-json@1` for `opencode-go`.
3. Launch the exact digest-pinned OpenCode Host Class on restricted egress.
4. Stage the credential into the writable runtime home only for the key-backed route.
5. Query the exact-host OpenCode model catalog.
6. Require at least one model for the selected OpenCode provider route.
7. Require the selected default model to appear in the observed catalog.
8. Delete the validation host and run-owned credential state.
9. Release the maintenance lease.
10. Persist only normalized model and runtime evidence.

MoonMind does not substitute a configured model when the provider catalog is empty. It does not silently select another model when the prior default disappears.

### Credentialless free-route admission

The `opencode-zen-free`/`none@1` route is admitted through one first-result
path that reuses the existing owners; no new free-model profile family, no
marketplace, and no new consent subsystem exist:

- plan-time admission (`_enforce_free_route_exact_catalog`) requires the
  selected model to appear exactly in the Provider Profile's persisted
  exact-host catalog before launch. A persisted catalog that lacks the ID
  fails closed with the `no_eligible_free_model` availability axis; a profile
  with no persisted catalog yet defers to exact-host qualification.
- bootstrap qualification (`_qualify_and_publish`) resolves the selected
  model with `resolve_model_exact` against the exact observed catalog, then
  freezes model ID, route/materializer, catalog/pricing/data-use evidence,
  and selection-policy version with the admitted attempt
  (`FrozenFreeModelAttempt` on `BootstrapResolved.freeModelAttempt`).
  A previously frozen bundle is rechecked before the renewed attempt without
  rewriting active inputs; expiry only refreshes the bundle at qualification
  time, never swaps provider/model inside a billed request.
- catalog readiness (`free_model_gate_reasons_for_profile`) surfaces the
  blocking axes through the normal Runtime/Profile UI with a clear reason and
  an explicit valid alternative: availability (exact catalog presence),
  capability (default effort against the model's actual supported values),
  and privacy (the recorded per-policy-version authorization from Settings).
  Saturated capacity stays on `omnigent_capacity_wait` /
  `profile_capacity_unavailable` as a wait state.

No trusted pricing feed has a production source, so production admission never
fabricates a zero price and is the single-route check above. Pricing-axis
evaluation and multi-candidate ranking (`rank_approved_candidates`) and the
bounded live-qualification record (`build_live_qualification_record`) in
`moonmind/omnigent/bootstrap/free_model_eligibility.py` are exercised only
hermetically; they claim no live inference.

## 9. Revalidation and freshness

OpenCode model-catalog evidence binds:

- the exact host image digest
- the exact OpenCode runtime version
- the materializer version
- the Provider Profile credential generation
- the selected default model
- the observation time

`OPENCODE_MODEL_CATALOG_MAX_AGE_HOURS` bounds observation age and defaults to `6`. A value of `0` revalidates only when image or credential identity changes.

Refresh is proactive: an observation is re-probed a bounded lead time *before*
it expires, so a healthy deployment never advertises a catalog it has already
declared stale. `OPENCODE_MODEL_CATALOG_REFRESH_LEAD_MINUTES` owns that lead.
Omitting it derives the lead from the interval — one tenth of the interval,
capped at five minutes — through the same code path an explicit value takes. An
explicit value is clamped to half the interval, because a lead at or beyond the
interval would make every observation stale the moment it was written.

Discovery needs refresh when:

- the host image changes
- the OpenCode runtime identity changes
- the credential generation changes
- the selected default model is absent
- the observation exceeds the configured age
- the observation is implausibly far in the future

The bootstrap reconciler revalidates connected profiles through their selected
materializer: the existing SecretRef for OpenCode Go and no credential for
OpenCode Zen. It does not request a new key. Discovery freshness is advisory for connected Profiles. A refresh, image change,
or failed background probe never removes a configured Profile from authoring or
revokes previously established credential readiness. The existing durable launch
phase reports preparation progress while the actual host verifies the selected
model and credential materialization. Missing-model errors name related exact IDs
from the last successful host read. Selecting one is explicit; retries never
substitute a model or account.

Revalidation attempts are bounded per image and credential generation. Failure to acquire the maintenance lease does not spend a provider probe attempt because no probe occurred.

One refresh is single-flight on a versioned evidence identity, so maintainers
that would produce interchangeable evidence share one probe; the lease rules are
owned by [Provider Profiles §9.4](../Security/ProviderProfiles.md#94-fairness-and-validation-identity).

A probe that completes after the state it assumed has moved on is not
committed. Evidence is written only when it names the image the pass ran
against, that image is still the pinned one, and the profile's credential
generation is unchanged; otherwise the pass defers and the next one re-probes
the current identity.

## 10. Advanced execution configuration

A representative OpenCode Agent Profile remains:

```yaml
profileId: omnigent-opencode-default
version: 1
digest: sha256:...
endpointRef: default
harness:
  id: opencode-native
  catalogRef: omnigent-harness-catalog:sha256:...
  implementationRef: omnigent-harness-implementation:sha256:...
source:
  kind: upstream
  upstreamId: opencode-native-ui
  upstreamVersion: ...
  upstreamSnapshotDigest: sha256:...
credentialSlots:
  - id: primary-model
    acceptedAuthModels:
      - own-auth
      - none
    acceptedProviderIds:
      - opencode
      - opencode-go
hostClassRef: omnigent-opencode@2
runtimePackRef: opencode-native-pack@1
launchPolicyRef: omnigent-on-demand@1
executionRealizerRef: generic-omnigent-host@1
model:
  qualifiedId: opencode-go/<model-id>
allowedLaunchPolicyRefs:
  - omnigent-on-demand@1
```

Users do not author image digests, harness implementation digests, runtime-pack commands, or credential paths.

## 11. Workflow execution

Workflow Create persists the stable top-level identity and immutable profile selection:

```yaml
agentKind: external
agentId: omnigent
executionProfileRef: <OpenCode Go Provider Profile ID>
parameters:
  omnigent:
    agentProfileRef:
      profileId: omnigent-opencode-default
      version: 1
      digest: sha256:...
    launchPolicyRef: omnigent-on-demand@1
    model: opencode-go/<model-id>
```

The trusted planner resolves the runtime pack, Host Class, image, materializer, support key, and `generic-omnigent-host@1` realizer. Temporal and the canonical session lifecycle do not branch on OpenCode as a top-level runtime identity.

## 12. Exact-host attestation

Before runner or session creation, the exact OpenCode host proves:

```text
selected image digest matches the selected Host Class
moonmind.omnigent.build_digest matches the pinned Host Class provenance
omnigent --version reports a parseable release in both server and host
command -v opencode succeeds
opencode --version reports a release (recorded as provenance, not a gate)
selected runtime pack matches opencode-native
host advertises the exact opencode-native implementation
credential generation is the acquired generation
credential file exists without printing its contents when the selected materializer requires one
credential ownership and modes are correct when credential state is materialized
non-selected runtime credentials are absent
workspace, Skills, and mounted tools match the plan
restricted egress is active
selected model is available to the exact credential
```

The selected-model probe uses Omnigent's portable OpenCode catalog helper inside the exact host when the normal host tunnel does not expose pre-launch OpenCode model options.

The runner-environment, OpenCode shell-environment, and model-catalog probes execute Omnigent's own portable helpers inside the exact host. The runner environment builder lives in `omnigent.host.connect`. The server-environment filter and CLI model catalog use `omnigent.harnesses.opencode_native.app_server` when the image contains the upstream `omnigent.harnesses` package (0.13 layout), or `omnigent.opencode_native_app_server` when that package is absent (0.12 layout). This selection inspects the admitted image, independently of the worker's installed package or the mutable image tag. MoonMind never reimplements those filters or changes the selected image, credential, or model. A missing helper, broken dependency, or signature drift in the selected layout fails with `OMNIGENT_HARNESS_BUILD_MISMATCH` (`align_host_build`); it never triggers a retry with the other layout or becomes a Skill snapshot, credential, or model failure.

## 13. Deployment configuration

The default OpenCode and shared host coordinates use the same repository:

```env
OMNIGENT_OPENCODE_HOST_IMAGE=ghcr.io/moonladderstudios/omnigent-host-moonmind
OMNIGENT_OPENCODE_HOST_IMAGE_TAG=latest
OMNIGENT_SHARED_HOST_IMAGE=ghcr.io/moonladderstudios/omnigent-host-moonmind
OMNIGENT_SHARED_HOST_IMAGE_TAG=latest
```

`OMNIGENT_SHARED_HOST_IMAGE_REF` selects the shared host pin that
`omnigent-opencode@2` launches. `OMNIGENT_OPENCODE_HOST_IMAGE_REF` is
deprecated: an explicit OpenCode pin is still honored for bootstrap judgment and
OpenCode credential validation but warns at startup naming the shared variable.
There is no `OMNIGENT_RUNTIME_HOST_IMAGE*` configuration or alias translation.
Omitting the OpenCode repository in direct API startup selects the same default
as Compose.
Mutable image and tag coordinates are resolution inputs only. Launch authority
is always the resolved digest, and explicit pins are never silently replaced.

Server and host version and build-label observation, including the optional
`OMNIGENT_BUILD_DIGEST` host pin, is owned by
[`SharedHostImage.md`](./SharedHostImage.md#server-compatibility-and-deployment-readiness);
a release-number difference alone does not quarantine an otherwise qualified
host. The resolver also runs
`services/omnigent/moonmind-host/verify-warm-plugin-cache.sh` against the exact
selected OpenCode image, proving plugin-enabled server startup with networking
disabled. A missing or incomplete cache, failed startup or probe timeout blocks
compatibility even when labels and versions match. Every reconciliation pass
still observes the live server, refreshes tags and rereads build labels. A
successful version or bootstrap probe is reused for up to an hour while its
image digest, platform and probe are unchanged (for a host, also the server
digest and build pin); a failed probe reruns on the next pass. Host Class
selection and advertised inventory consume that verdict until reconciliation
succeeds.

Host admission uses observed deployment authority. On the default mutable-tag
path the resolver judges the freshly resolved tag first and
the currently admitted host second, and the first candidate that passes the
full compatibility ladder becomes launch authority. When the registry has
already published a new host, the admitted host stays authoritative if the new
image fails its own qualification. The new image is recorded as
`opencodeHostCompatibility.pendingHost` (image ref, host build, host version,
and failure code). A host that fails its bootstrap probe or contradicts
`OMNIGENT_BUILD_DIGEST` must be repaired or republished. Once the failure is
cured, the fresh tag passes and
replaces the admitted host. When server evidence is temporarily unavailable
(for example while the Omnigent container restarts) nothing is judged and the
admitted host is retained as the persisted ref. Quarantine is reserved for the
case where no candidate passes qualification. An explicit
`OMNIGENT_OPENCODE_HOST_IMAGE_REF` pin is a single candidate: a failed pin is
quarantined and never silently replaced. When the shared
host coordinates resolve to the same image the OpenCode path judged, the
shared ref follows the admitted digest so Codex and Claude Host Classes use
the same qualified image. A shared image that differs (for example an
explicit `OMNIGENT_SHARED_HOST_IMAGE_REF`) receives its own verdict,
`sharedHostOpencodeCompatibility`, because `omnigent-opencode@2` launches it;
only a ready verdict for that exact server/host pair admits the class.

## 14. Image release and compatibility

Release publication is owned by
[`SharedHostImage.md`](./SharedHostImage.md#publication). For OpenCode, every
release build must show plugin-enabled `opencode serve` becoming ready from the
warm plugin SDK cache with networking disabled before the manifest publishes.
Deployed server and host tags resolve independently; a new image becomes launch
authority only after its bootstrap checks pass, so a failed new image leaves the
previously admitted host available. An ordinary MoonMind update advances changed
mutable server and host inputs, including the API and worker consumers of those
refs, through the deployment controller.

## 15. Qualification and support

Ordinary execution is certificate-independent: a compatible, authorized workflow must not become unrunnable merely because a historical qualification certificate is missing, stale, or names another policy revision. Certification below is a separate truthful observation, or an additional requirement when the operator deliberately selects strict certification (`protected` or `deployment`). Bootstrap qualification reporting is best-effort for ordinary readiness and never a synchronous launch prerequisite.

Certified support remains combination-specific. Qualification binds at least:

```text
MoonMind commit
Omnigent server and shared host build
host image digest and architecture
opencode-native implementation
opencode-native-pack version
OpenCode CLI version
selected credential materializer version (`none@1` or `opencode-auth-json@1`)
Provider Profile compatibility class
Agent Profile version
Host Class and launch policy
selected model and effort
execution realizer
required capabilities
```

A shared-image Codex or Claude pass does not qualify OpenCode. An OpenCode pass does not qualify Codex or Claude.

Protected support classification remains bound to the complete exact support
key, including model, effort, normalized options, and Required Capabilities.
The default local deployment-qualification path instead binds the immutable
runtime substrate and credential compatibility class. Per-run model/options
and Required Capabilities are admitted independently through class admission,
provider/runtime validation, and exact-host model attestation, so selecting a
valid launch-ready Provider Profile does not require changing the runtime
default or manual requalification.

The agent source is admitted the same way and is likewise excluded, for every
materializer class. A deployment qualifies a harness, host, image, realizer,
and credential class; which agent runs on it is per-run work identity, proven
at launch by plan verification against the presented Agent Profile artifact
and by catalog sync and the trust record. Binding it here instead qualified
only the Agent Profile version that happened to be active, so a schedule,
checkpoint, or in-flight execution pinned to an earlier snapshot could never
be requalified. The credentialless `none@1` fast-path additionally ignores
volatile build digests (server/host builds, harness implementation, vendor
runtime); auth-bearing materializers keep every build digest exact, so a
secret mount never qualifies across builds.

The deployment evidence publication retains one independently signed entry per
exact support combination, across every launchable materializer class. A
publish replaces only the exact combination it requalifies: another entry in
the same deployment-scoped class is evidence it did not supersede, and may be
the only document a retained or rolled-back worker generation can match.
Expired and unverifiable entries are dropped on the next publish, which bounds
the file to the evidence TTL. Admission selects the most recently generated
usable document for the requested class and reports the bounded reason when
none is usable, so routine expiry stays distinguishable from a combination
this deployment never qualified.

Conformance tiers and live-smoke boundaries are owned by
[`ConformanceAndLiveSmoke.md`](./ConformanceAndLiveSmoke.md); rollout states
and promotion by [`RuntimeProviderRollout.md`](./RuntimeProviderRollout.md).

## 16. Deployment upgrades and rollback

Operators selecting explicit image pins update the server and host as a
compatible pair. Existing pins remain authoritative until changed; adopting a
new MoonMind revision does not silently switch an old deployment to another
image. The selected image must pass bootstrap admission and exact-host
qualification before new plans can use it.

The OpenCode Host Class's resolved image and qualification evidence bind the
exact immutable digest. Updates and rollbacks
change future selection. They do not rewrite an admitted execution plan or
silently use another digest for an in-flight run.

## 17. Non-goals

This document does not authorize:

- sharing OpenCode credentials with Codex or Claude Code
- one all-powerful Host Class merely because the image contains several CLIs
- treating installed binaries as production support
- workflow-authored runtime packs, image refs, probes, mounts, or Docker options
- package installation during workflow launch
- silent fallback to Codex, Claude, a direct runtime, another model, or another Provider Profile
- rewriting immutable image selections in existing execution plans

## 18. Strategic rule

OpenCode is a generic-host harness, not a special case: its differences from Codex and Claude Code belong in runtime-pack registration, credential materialization, exact runtime and authentication probes, capability normalization, and combination-specific support evidence. Adding a harness is data, not lifecycle code ([Omnigent Module Architecture §6](./OmnigentModuleArchitecture.md#6-adding-an-approved-harness)).
