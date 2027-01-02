# Workspace locators

Omnigent locator and mount classes are constrained by
[Omnigent Policy Authority](../Omnigent/PolicyAuthority.md).

## Hybrid session and workspace authority

Workspace authority comes from the workspace plane of the frozen capability,
independently of session identity. Omnigent accepts a MoonMind `sandbox` locator
and mounts it at `/workspaces/run` in on-demand hosts. MoonMind captures
repository state through `workspace.capture_checkpoint` and restores it through
`workspace.apply_checkpoint`, retaining normal containment, digest, and symlink
checks. Omnigent session restore never applies a local archive, and workspace
restore does not require the original Omnigent host.

On-demand hosts share one daemon attachment resolver.
A local daemon receives worker-visible bind sources. A remote daemon receives
the deployment's named workspace volume and a containment-checked relative
subpath for the repository, Skill projection, runtime scripts, and login-shell
profile file. A volume's reported storage mountpoint is not a portable bind
source: Docker Desktop can expose an empty directory at that path. Initialization
and host launch must resolve the same written projection through the volume.

Checkpoint step-input materialization binds its complete current input selection
in the sandbox readiness record before writing inputs. A restoring generation
permits no additions; only a strictly verified baseline advances to projecting.
Retries revalidate artifact authority and bytes, reuse the recorded optional
selection, and account only for exact verified input outputs when comparing the
saved repository. The sandbox owner fence covers staging, promotion, readiness
and runtime ownership of inputs and their private parent directories. Partial
downloads stay in owner-scoped import staging outside the repository. Previously
saved inputs remain baseline work. An identical current input can reuse a verified
saved regular file without rewriting it or
excluding it from saved Git status and file checks. Conflicting saved paths and
unbound additions are retained and reported, never cleared to make verification
pass. Completed generations verify their current inputs without recreating later
deletions. Whole-directory loss reopens the same generation for strict checkpoint
reconstruction before any candidate writes. Completed legacy readiness keeps its
existing behavior; an interrupted legacy projection without enough selection
evidence stays blocked with its work intact.

Sandbox archive safety checks use the same membership rules as archive capture.
Excluded Skill projection trees (`.agents/skills` and `.gemini/skills`) are neither
archived nor grounds for rejecting a checkpoint because of their links or owner.
Included links must still resolve within the authoritative workspace, including
links that reach an external target through an excluded projection. Runtime Skill
materialization owns projection validation; checkpoint capture never follows or
repairs those excluded trees.

The Codex harness path (canonical identity `agentKind=external`, `agentId=omnigent`, nested harness `codex-native`) applies this authority contract as specified by [`docs/Omnigent/CodexCreateToHostContract.md`](../Omnigent/CodexCreateToHostContract.md) and reconciled end-to-end by [`docs/Omnigent/NormalCodexProductPathReconciliation.md`](../Omnigent/NormalCodexProductPathReconciliation.md). Workflow Create never authors absolute paths or daemon bind sources.

Durable workflow payloads identify workspaces with the discriminated
`workspaceLocator` contract. A sandbox locator carries `workspaceId` and a relative
subpath; a managed-runtime locator carries `runtimeId`, `agentRunId`, and a relative
subpath; an external-state locator carries only an artifact reference. Locators are
compact identities, never host filesystem paths.

Only the owning worker resolves a locator. Sandbox resolution is rooted below
`temporal_sandbox`. Managed-runtime resolution requires the current runtime and run
identity to match the durable run-store record. Canonicalization is followed by a
root-containment check, so traversal and symlink escapes fail. External state is
resolved by its artifact owner and is rejected by local archive, git-effect, and
apply operations. Authority and identity failures use stable
`WORKSPACE_AUTHORITY_MISMATCH`, `WORKSPACE_IDENTITY_MISMATCH`, and
`WORKSPACE_LOCATOR_UNSUPPORTED` codes.

During the Temporal replay window, checkpoint activities continue to read legacy
`workspacePath` and `workspaceRootRef` fields. New producers prefer
`workspaceLocator`; they do not derive a new authority from an old absolute path.
The legacy fields can be removed after all histories recorded before this contract
have passed their retention and rollback windows. Activity workers increment the
OpenTelemetry counter `moonmind_workspace_locator_legacy_path_usage` with an
`operation` label whenever checkpoint capture, git-effect classification, or
recovery/apply consumes a legacy path field; operators use this counter to
determine when the compatibility window can close.

For optional Git object reuse, set `MOONMIND_GIT_PACK_REUSE=1` on the
agent-runtime worker. After exact source-read admission and authentication,
Git borrows a scoped service-owned bare reference during cloning. The remote is
still contacted with the run's own credential, and only the current remote
refs and requested pin are checked out. Git dissociates and verifies object
integrity before the checkout is published. A failed or unavailable reference
falls back to a fresh private clone. Workspaces and saved work never rely on
the cache, even when the original host and reference are gone.

The cache is keyed by admitted repository, principal, owner, connection
revisions, and local volume. Shared read leases permit concurrent clones;
a nonblocking exclusive lease governs seed publication and eviction. Seeds
come from a trusted private clone, with no network, credential or hardlinks.
The logical reference-cache cap is 4 GiB. Idle entries expire after 24 hours during acquisition and the existing
workspace janitor; a generation also expires after 48 hours even with regular
use. Live reference readers prevent eviction. The daemon itself holds the shared
filesystem lease for the bounded clone, so a lost worker cannot release the
cache's last reader. An image without flock/timeout support uses a private
clone instead. On filesystems
supporting Linux copy-on-write and range deduplication, packs with identical
bytes can share physical extents while retaining independent inodes. On
unsupported filesystems, dissociation still saves remote transfer but keeps
private full object copies; no physical storage reduction is claimed there.
Logs distinguish reference hits, clone duration, seed and pinned logical
bytes, Git's approximate reported pack transfer (when available), and
kernel-confirmed physical sharing.
