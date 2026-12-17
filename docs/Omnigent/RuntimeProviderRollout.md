# Agent Backend Selection and Rollout Controls

**Document Class:** Module Contract Specification  
**Owners:** MoonMind Platform  
**Authority:** Selection and rollout controls in `moonmind/omnigent/runtime_provider_rollout.py`; not a permanent promotion platform

## Related documents

[Backend strategy](PrimaryRuntimeProviderStrategy.md), [Harness, Provider Profile, and Backend Selection](../UI/HarnessProfileBackendSelection.md), [Omnigent module entrypoint](README.md), [Contract Ownership](ContractOwnership.md), [Provider Profiles](../Security/ProviderProfiles.md), and [Docker Compose updates](../Steps/DockerComposeUpdateSystem.md).

## Advance organizer

`runtime_provider_rollout.py` owns one versioned per-combination policy that answers whether a combination may be a new-work default, an explicit-only choice, a labeled direct compatibility path, or nothing, plus the one new-work stop control (§5). Ordinary supported work must not need operator-authored rollout JSON: the built-in policy is derived from the shipped qualification switches. These controls are transition tools. Remove or fold them together with their actual consumers; never simplify by setting every gate true or adding another policy facade.

## 1. Authoring and identity

Ordinary authoring uses **Harness and one Provider Profile**. **Backend** is Omnigent and is not an ordinary selector; the direct compatibility Backends appear only under Advanced ([selection design](../UI/HarnessProfileBackendSelection.md)). The Profile's account, harness compatibility, and meaningful execution choices determine its resolved configuration. Internal target, harness descriptor, Host Class, and realizer are not additional controls. Profile `runtime_id` remains a harness-ownership field, not Backend identity.

`RuntimeProviderCombination` records exact harness, implementation, Agent Profile compatibility, provider runtime/class, Host Class, runtime pack, materializer, launch policy, host mode, architecture, model class, realizer, and path class. Its digest and explicit `not-applicable` values keep their meaning in recorded data, but the hash is not a compatibility policy. Required interfaces, isolation, credential handling, architecture, and requested capabilities decide whether an operation can run; a changed SHA, image digest, or patch version alone is not incompatibility. Artifact integrity and source-control concurrency checks remain.

## 2. Rollout states

| State | Meaning |
| --- | --- |
| `disabled` | No execution through that row. |
| `retired_for_new_work` | Not offered for new authoring; recorded work keeps executing on its recorded realizer. |
| `direct_compatibility_only` | Explicit labeled compatibility choice. |
| `explicit_only` | Explicit choice, not an automatic default. |
| `canary` | Explicit choice for the row's exact cohort allowlist; outside it the row is `explicit_only`. |
| `preferred`, `new_work_default` | Eligible to be offered as a default. |

State names do not grant access, attest a host, or prove current support. Preserve their decode semantics for retained histories, and do not add a replacement state set.

## 3. Rules and built-in rows

Rules match exact declared dimensions, use `*` as the selector wildcard, and apply specificity/order. An unmatched combination becomes `explicit_only` with `combination_not_registered`: a default-selection result, not execution authorization. Explicit unknown or incompatible choices fail before effects instead of guessing another runtime.

| Target | Built-in state |
| --- | --- |
| `codex.generic-omnigent` | `new_work_default`; `disabled` when `MOONMIND_OMNIGENT_GENERIC_CODEX_QUALIFIED=false` |
| `codex.legacy-profile-bound-omnigent` | `retired_for_new_work`; classifies recorded plans, which fail closed with `OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE` |
| `claude.generic-omnigent` | `explicit_only` (reached by choosing an Anthropic Profile); `disabled` when `MOONMIND_OMNIGENT_GENERIC_CLAUDE_QUALIFIED=false` |
| `opencode.generic-omnigent` | `new_work_default`; `disabled` when `MOONMIND_OMNIGENT_OPENCODE_ENABLED=false` |
| `codex.direct`, `claude.direct` | `direct_compatibility_only` (`codex_cli`, `claude_code`) |

The qualified/enabled switches state what this deployment qualifies; stop incidents with §5.

## 4. Readiness

Readiness fails closed for promoted rows only. A `preferred`, `new_work_default`, or `canary` row whose launch readiness, model qualification, architecture, host mode, or Provider Profile availability is missing is demoted to `explicit_only` with the exact reason. Support-evidence freshness demotes a row only under explicit strict certification (`MOONMIND_OMNIGENT_EVIDENCE_POLICY=protected` or `deployment`); ordinary installations keep it as an advisory observation. An `explicit_only` result is neither full qualification nor a default for every caller.

Separate a supported-but-busy Profile from an unsupported configuration and an unavailable observation. An advisory catalog/probe refresh failure preserves valid choices and drafts. Bounded waits and retries stay with their owner and cannot change identity or billing policy.

## 5. Canary cohorts and the stop control

`MOONMIND_OMNIGENT_RUNTIME_PROVIDER_CANARY_COHORTS` lists this deployment's cohort membership, matched against a rule's exact allowlists. Cohorts are not a steady-state requirement for a single-operator installation; do not extend their dimensions or require a canary to remove dead configuration.

`MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK` is the one control that stops new Omnigent work. It takes a comma-separated set of controls, also applied over a policy document; unknown values fail fast:

- `stop_new_generic_codex_admission`, `stop_new_generic_claude_admission`, `stop_new_opencode_shared_image_admission`: disable that harness's generic rows.
- `stop_all_new_omnigent_work`: disable every Omnigent row.
- `disable_native_interactive_chat`: accepted, but no surface currently acts on or reports it.
- `restore_legacy_or_direct_default`: demote default generic rows to `explicit_only` and make still-supported direct rows that declare themselves restorable the default. Recorded profile-bound Codex plans cannot become a new-work default.

Controls apply when a plan is compiled, so they affect future admission only: session admission never consults them, and an interrupted Step's successor that cannot be recompiled keeps its recorded plan. A stop never substitutes another account or runtime. The direct lane closes separately at `MOONMIND_CODEX_DIRECT_RETIRED_AT`.

The former `OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE` is folded in: startup rejects any value but `none`, including one set as a key of the `FEATURE_FLAGS` JSON value, with an error naming the equivalent control, so a kept stop never silently re-enables work. Persisted plans keep their recorded `rollbackPolicyVersion`. Rolling back to an older installation is a separate operation subject to real data/schema/history compatibility.

## 6. Recorded plan authority

`OmnigentExecutionPlanPayload.runtimeProviderRollout` records the admission decision:

```json
{
  "policyVersion": "moonmind.omnigent-runtime-provider-rollout/v1",
  "policyGeneration": 1,
  "combinationKey": "omnigent-runtime-provider-combination:sha256:...",
  "targetId": "codex.generic-omnigent",
  "pathClass": "generic_omnigent",
  "state": "new_work_default",
  "ruleGeneration": 1,
  "reasonCode": "rollout_new_work_default"
}
```

Original omission and hashing rules stay with the loader; never add fields to old records or recompute their hashes. Already-started attempts keep the identity and evidence of what they ran. A fresh admitted recovery can use a compatible installed runtime while preserving meaningful choices and saved work, but restored content never restores old leases, credentials, or approval to repeat effects.

## 7. Shared selection boundary

`resolve_runtime_target_selection` in `moonmind/workflows/executions/runtime_target_selection.py` is the integration point for Create, presets, schedules, edits/reruns, fresh retries, Checkpoint Branches, remediation, continuation, API/MCP, worker normalization, and dashboard projections. `new_work_runtime.py` resolves Create and schedule admission through it. Admission composes it with Provider Profile/configuration selection.

Omitted or default-equivalent Backend intent resolves to Omnigent through this boundary, so hiding a selector cannot reactivate a direct default. Defaulted, explicit, and inherited input stay distinct from the resolved backend and configuration. Contradictory harness/profile/backend combinations fail before credential or host effects. A stale display response cannot override a selected Profile; a genuinely unavailable path reports the affected choice and its correction rather than switching realizer, account, source, model, host mode, or publication intent.

### Schedules

New occurrences follow installed runtime selection with their authored harness/Profile, model/cost/privacy, source, and publication intent. A schedule has no target pin of its own: `runtimeProviderTarget` records the last resolution as provenance, and adopting a new target advances the schedule revision while keeping identity, cadence, paused state, and choices. A stored, retired `runtimeProviderTargetUpdatePolicy` is ignored and dropped when the schedule's authority next advances. Patch updates never require recreating or reapproving schedules.

## 8. Observing rollout state and telemetry

Rollout state is visible where Create consumes it. `GET /api/omnigent/execution-readiness` reports each generic target's `rolloutTargetId`, effective `rolloutState` (after rollback controls), `rolloutGeneration`, and `rolloutPolicyVersion`; it and `GET /api/omnigent/codex-catalog-readiness` report `runtime_provider_rollout_unavailable` when no matching row admits selection. An open Create page rereads the generic targets every five seconds until its selection is available, then once a minute, so it can briefly trail a rollback; admission decides from current state. Metadata access never confers launch authority, and raw credentials or private runtime state never enter it.

Telemetry is observational: its failure must not change selection, execution, save outcome, or cleanup. Basic diagnosis uses logs and operation records and needs no LLM or metrics exporter.

## 9. Configuration

Codex runs only on the shared realizer. A custom policy and the stop control remain authoritative and fail closed when the shared row is unavailable. Recorded profile-bound plans and profiled plan-less requests fail closed; the OAuth host janitor and credential maintenance reclaim hosts those runs recorded, and historical readers remain until retention or lossless migration permits removal.

The rollout, rollback, cohort, and qualified/enabled inputs are read by `runtime_provider_rollout.py` and shipped in `.env-template`. `MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLOUT` is normally empty, selecting the built-in policy; a complete JSON policy document overrides it, and invalid configuration fails fast. Clear a stale upgraded value to follow the installed default. Ordinary versus strict certification is selected by `MOONMIND_OMNIGENT_EVIDENCE_POLICY`: omitted, blank, or `either` is certificate independent; explicit `protected` or `deployment` keeps strict validation ([Conformance and Live Smoke](ConformanceAndLiveSmoke.md#deployed-release-support-evidence)).

Keep bootstrap values at the deployment boundary, Preferences in the Settings resolver, and Secrets/Profiles separate. An unambiguous obsolete value may be migrated once or reported as unused; a conflicting security-sensitive setting must not silently disappear.

## 10. Rollback runbook

The [portable deployment controller](../Steps/DockerComposeUpdateSystem.md) owns general deployment repair. For a harness-specific incident:

1. Read `GET /api/omnigent/execution-readiness` and confirm the affected target's `rolloutTargetId`, `rolloutState`, and `rolloutGeneration`; §5 names the control for each harness.
2. Set `MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK` to the narrowest control that covers the incident. Prefer a per-harness control over `stop_all_new_omnigent_work`.
3. For a still-supported direct compatibility default, use `restore_legacy_or_direct_default` explicitly. Stopping shared admission fails closed; it does not substitute another lifecycle.
4. Restart the API and worker services so the new policy is read.
5. Confirm the affected targets now report the expected `rolloutState`; a stopped target reports `runtime_provider_rollout_unavailable` and offers no Provider Profiles.
6. Active executions keep running under their recorded plan and realizer. Historical reads, replay, artifacts, and cleanup are unaffected in every mode.

When retiring a component, resolve its actual active session, credential, cleanup, replay/reset, and data-preservation uses first. Missing visibility is unknown, not permission to delete; a dead alias or unused reader needs caller evidence, not live-provider criteria. Never delete histories, profile-owned OAuth homes, or the only recoverable workspace to make a gate pass.

## 11. Non-goals

No new policy/retirement registry, compatibility fingerprint, event/state service, permanent candidate/retained fleet, account model, or per-harness lifecycle. No universal manual approval or live-canary prerequisite for cleanup. No silent authority substitution or weakening of required security and history behavior.
