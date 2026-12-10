---
doc_type: ModuleContractSpecification
owner: reliability
---

# Codex Conformance Canary

## CONTRACT-001 Live Long-Command Canary

MoonMind maintains a credentialed provider-verification canary for long-running
foreground commands in managed Codex sessions. The canary runs a managed Codex session with
a harmless foreground command that outlives the first tool yield, is polled at
least once after that yield, writes `var/conformance/long_command_result.json`
only after the helper process exits, and returns a terminal result that
references that marker.

The canary must not mutate GitHub, create a pull request, or write outside the
isolated canary workspace except for the marker.

## CONTRACT-002 Compact Evidence

Each run publishes one compact JSON result using
`moonmind.codex_conformance.canary.CodexCanaryEvidence`. The result includes the
candidate image digest, Codex CLI and app-server versions, MoonMind build SHA,
scenario version, run/session/turn correlation IDs, ordered timestamps, marker
artifact ref, compact protocol event summary, and stable pass/fail reason code.

The evidence must not include raw authentication material, full environment
dumps, unrestricted transcripts, raw terminal scrollback, or provider-native
credential payloads. Secret-like values fail validation before publication.

## CONTRACT-003 Failure Classification

Provider availability and protocol conformance are separate outcomes. Provider
outages use `CANARY_PROVIDER_UNAVAILABLE`; protocol and lifecycle failures use
stable canary reason codes such as `CANARY_TOOL_PROTOCOL_INCOMPATIBLE`,
`CANARY_TERMINAL_MARKER_MISSING`, `CANARY_SESSION_TERMINATED_EARLY`,
`CANARY_PROCESS_ABANDONED`, `CANARY_DUPLICATE_EXECUTION`, and `CANARY_TIMEOUT`.

## TEST-001 Manual Invocation

Run the live canary only in a credentialed environment with a running MoonMind
API and a managed Codex profile:

```bash
export MOONMIND_API_URL="https://moonmind.example"
export MOONMIND_API_TOKEN="..."
export MOONMIND_CODEX_CANARY_PROFILE_REF="codex-default"
export MOONMIND_CODEX_CANARY_CANDIDATE_DIGEST="sha256:..."
tools/test_codex_provider.sh
```

For a direct local run without Compose:

```bash
python tools/run_codex_conformance_canary.py \
  --candidate-digest "$MOONMIND_CODEX_CANARY_CANDIDATE_DIGEST" \
  --candidate-ref "ghcr.io/moonladderstudios/moonmind:candidate" \
  --output artifacts/codex-conformance/canary-result.json
python -m moonmind.codex_conformance.canary check \
  --result artifacts/codex-conformance/canary-result.json \
  --candidate-digest "$MOONMIND_CODEX_CANARY_CANDIDATE_DIGEST"
```

The evidence checker verifies the supplied candidate digest and rejects results
older than 72 hours by default. Use `--max-age-hours` to set the window.

## TEST-002 Alerting

The nightly `Provider / Codex Conformance Canary` workflow resolves the
digest of the app's `latest` tag. If a previously passing digest fails, compare
its reason code and evidence with the last passing result for that digest.
To roll back a deployment, use the controller to select a previous compatible
image. See [deployment rollback](../Steps/DockerComposeUpdateSystem.md#15-failure-and-rollback-semantics).
