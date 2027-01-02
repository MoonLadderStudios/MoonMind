# GitHub Issue Status State Machine

**Document Class:** Canonical declarative  
**Viewpoint:** System / Feature Design View  
**Owners:** MoonMind Platform + Workflow Runtime + GitHub Integration  
**Audience:** Workflow, preset, GitHub adapter, recovery, and dashboard contributors and operators  
**Authority:** GitHub issue lifecycle labels, selection eligibility, attempt handoffs, and cross-deployment recovery behavior. Existing execution, checkpoint, publishing, and merge contracts retain their respective authority.  
**Owning Surface:** Trusted GitHub issue operations and workflow terminal/reconciliation boundaries  
**Implementation owners:** [Lifecycle](../../moonmind/workflows/temporal/github_issue_lifecycle.py), [attempt protocol/accounting](../../moonmind/workflows/temporal/github_issue_attempts.py), [selection](../../moonmind/workflows/temporal/github_issue_search.py), [lease guard](../../moonmind/workflows/temporal/github_issue_claim_lease.py), and [claim recovery](../../moonmind/workflows/temporal/github_issue_claim_recovery.py).

**Related Docs:** [Workflow Presets System](WorkflowPresetsSystem.md), [Workflow Publishing](WorkflowPublishing.md), [Checkpoint Branch System](CheckpointBranchSystem.md), [Workflow Remediation](WorkflowRemediation.md), [Step Executions and Checkpointing](../Steps/StepExecutionsAndCheckpointing.md), and [PR Merge Automation](PrMergeAutomation.md).

This document defines desired behavior, not implemented or deployment-tested capability. Implementation tracking and rollout notes belong in issues or temporary execution artifacts, not this design.

## 1. Purpose and design decision

An issue's objective can outlive workflow attempts. Labels describe lifecycle; one comment per attempt records ownership and recovery; ordinary PRs/branches hold portable code. Three independent deployments can coordinate through GitHub without sharing Temporal, databases, artifacts, or sessions.

Coordination is advisory, not an exclusive lock or fence. Participants renew bounded leases or lose shared-write authority. Expiry permits reassessment, not a claim that writers stopped, work vanished, or implementation completed. Stale labels and cleanup obligations cannot create permanent ownership. Ordinary worker disappearance alone does not require attention.

| Concern | Authority |
| --- | --- |
| Lifecycle stage | Requirements and PR evidence |
| Current reservation | Valid unexpired lease |
| Outstanding preservation/cleanup | Attempt cleanup record |
| Intentional automatic-work stop | Explicit attributable hold |

Available work needs no `status: todo`/`status: ready` label. Availability permits assessment, not unrestricted execution or disregard of prior work.

## 2. State vocabulary

The four canonical open-issue status labels are:

| State | GitHub representation | Meaning | Search and Implement admission |
| --- | --- | --- | --- |
| Available | Open issue with no MoonMind status label | No active or exceptional lifecycle state is declared | Potentially eligible after direct reads, prior-work inspection, and other gates |
| In progress | `status: in-progress` | An attempt is preparing, assessing, implementing, verifying, or repairing work | Excluded from new independent implementation |
| Recovery needed | `status: recovery-needed` | A stopped attempt left a safe, explicit continuation handoff | Eligible for continuation, subject to evidence, budget, and cooldown |
| Code review | `status: code-review` | A verified implementation has been published for the admitted review/merge journey | Excluded from ordinary implementation search |
| Needs attention | `status: needs-attention` | An unresolved decision, stop request, conflict, unsafe recovery, or exhausted budget requires intervention | Excluded from automatic implementation |
| Closed | GitHub issue state is closed | GitHub records a terminal disposition | Excluded regardless of labels |

Labels such as bug, feature, priority and component do not alter lifecycle. Scope and prerequisite checks still apply: issue dependencies resolve on closure, explicit PR dependencies on merge. PR references cannot be tracked child issues. The `manual-only` label blocks automated implementation (section 5.4).

`searchEvidence` reports exclusion counts and bounded samples (20 candidates, up to 10 attempt/comment identities per ownership conflict). Ownership blocks report `unresolved_issue_attempts`; IDs are diagnostics, not writer proof. `selectedIssueAuthor` appears only after reservation succeeds.

A search selecting nothing saves an [explanation](../../moonmind/workflows/temporal/github_issue_search_explanation.py) with the run: each sampled issue's reason, open prerequisite or retry time, and whether the queue was empty, waiting, excluded, or unreadable. Waiting only on held issues counts as excluded: rerunning cannot help. Unreadable evidence fails the run: that issue may be ready.

Issue implementation uses `Refs` for outstanding acceptance checks. The Code Review handoff retains the verified PR revision and its outstanding criterion descriptions; the full disclosure stays in the revision-bound report. GitHub can process closing directives before MoonMind checks the merge. MoonMind may repair a native merge-triggered closure only when the existing verified review claim names this PR, the current issue has only the Code Review lifecycle label and no operator hold, and GitHub attributes its latest closure to that exact merged PR or commit. It writes the remaining verification handoff first, then rechecks ownership and closure attribution before reopening. Independent closures remain untouched; no new implementation or retry budget is authorized. When an accepted publication is retained before a status read, its exact-revision verification gap pointer is retained atomically with it. Review recovery restores that pointer. A missing current disclosure cannot clear known outstanding criteria on the controlling claim; an explicitly cleared, authenticated disclosure can supersede the historical pointer.

The post-merge activity reads the admitted publisher’s latest disclosure for the merged revision, even on unmarked PRs. Missing promised comments and unreadable history fail the handoff. A cleared disclosure supersedes the PR snapshot. Outstanding checks leave issue and project completion unconfirmed. Once the target contains the merge, the workflow records delivery with `verification_blocked` and a redacted preview of the outstanding checks. A no-diff completion also requires every mandatory criterion to be verified against the authoritative target revision. A dispatched evidence run can be read using an explicit receipt binding repository, run and attempt, workflow identity/ref/revision, candidate revision, correlation key and display title, with a named artifact. Its workflow revision can differ from the candidate, but the immutable candidate commit/tree and exact run must be verified separately. Receipt validation and artifact collection alone do not establish acceptance, authorize dispatch, or establish deployed qualification.

When the local owner of a verification-blocked Code Review claim has completed, recovery can preserve and release the exact merged subject only after proving that its descendants and writers stopped, its work is saved, the recorded actor and retry lineage still control the issue, and its merge is contained in the current target. Normal recurring selection can admit the resulting Recovery-needed handoff from its durable local receipt. The successor verifies outstanding criteria against the current target rather than implementing or publishing the merged source again. Only structured, validated evidence of an implementation defect can admit a bounded source repair. Missing proof does not complete the issue or authorize another source PR. If a verification-only successor stops without a new publication, the same preservation checks retain its exact subject and unresolved obligations under the successor attempt. Ordinary retry accounting still applies. A live owner, changed merge, unpublished source work, hold or exhausted allowance cannot create another verification attempt.

Verified completion adds `status: done`, retires ordinary In progress or Code review labels and preserves holds. A not-planned closure does not establish implementation. Open issues carrying `status: done` stay unavailable.

### 2.1 State interpretation

A settled open issue has zero or one canonical status. Other combinations block admission until evidence reconciles them, except intentional `needs-attention` + `in-progress` while stop is unknown. That pair settles as Needs attention; authorized hold resolution clears both labels so the retained in-progress label cannot re-block it.

Unknown status/format requires classification. Superseded labels are not newly emitted or bulk-cleared. An in-progress label with no attempt comment is leftover bookkeeping whoever applied it, because the claim protocol posts its comment first; reconciliation removes it. Operators hold work with `manual-only` or `status: needs-attention`.

## 3. Transition contract

Transitions require authenticated GitHub reads, validated attempt evidence, and the admitted operation policy. A workflow's terminal status and the issue's next-work state are distinct facts.

| From | Evidence or event | To | Required outcome |
| --- | --- | --- | --- |
| Available | Candidate passes admission and announces its attempt | In progress | Preserve the exact selected issue and inspect prior work before editing |
| Recovery needed | Prior writer is stopped, handoff is usable, and continuation is admitted | In progress | Bind the new attempt to its predecessor and preserved work |
| In progress | Internal retry, remediation iteration, or legitimate execution wait | In progress | Keep the same attempt active rather than release between steps |
| In progress | Implementation satisfies the controlling gates and PR publication is verified | Code review | Link the exact PR/head and record who owns any remaining review journey |
| In progress | Attempt ends with unfinished, portable work and automatic continuation is safe | Recovery needed | Stop writers, preserve work, and publish the continuation handoff |
| In progress | Attempt ends with no work to preserve and fresh retry is safe | Available | Retain failure history and retry restrictions before removing the active status |
| In progress | All valid version-2 leases expired, with complete trusted comments and no hold or other status | Available for assessment | Retain every attempt and prior-work reference; expiry proves loss of claim authority, not stopped processes or absence of work |
| In progress | Stop is uncertain, evidence is missing, recovery is unsafe, or budget is exhausted | Needs attention | Preserve blocking information and explain the required intervention |
| In progress | The deployment could not start a runtime, so no agent ever ran | Available | Retain the attempt in lineage without charging the issue's allowance, and record its back-off |
| In progress or Code review | Objective is verified satisfied on its intended destination | Closed | Apply the existing authorized completion policy, including no-change completion when qualified |
| Code review | Existing owner or explicitly admitted PR repair starts editing | In progress | Continue the same PR under the existing review/repair contract |
| Code review | Review owner ends before the remaining authorized work is complete | Recovery needed or Needs attention | Record whether the next action is PR repair, verification, or review/merge continuation |
| Any open state | Intentional cancellation or operator hold | Needs attention | Do not automatically schedule a replacement or reset the issue to available |
| Needs attention | Authorized resolution establishes a safe next action | Available, Recovery needed, Code review, or Closed | Record the resolution and preserved-work disposition before releasing the hold |
| Closed | Human or authorized policy reopens the issue | Reassess | Do not infer fresh work or completion from old labels |

All other transitions require an explicit decision under the existing authority contracts. Only an explicitly declared claim lease can expire. Workflow timeouts, old progress timestamps, and missing local records do not create that authority. Expiry never proves completion, safe workspace deletion, or an exact resume checkpoint.

Only attempts capable of producing work consume retry allowance. Complete controlling history proving no agent child started permits `runtime_unavailable`: retained lineage, no charge or attention escalation, portable cooldown from termination rather than later sweep time. An audited retry reset restarts lapse escalation without discarding unnamed attempts or their existing deadlines. An idle search reports the earliest known retry window. The [recovery owner](../../moonmind/workflows/temporal/github_issue_claim_recovery.py) recognizes bounded pre-launch admission/capacity histories, including legacy lease expiry; failed admission or another underlying cause is not proof. Required provider-slot cleanup must finish first.

A version-2 `in_progress` attempt whose lease lapses also remains in lineage without a charge. Before dispatch (`preparing`) it carries the single unavailable-runtime window; dispatched lapses double backoff, capped at one day. Preserved work still routes to continuation. Version-1 unfinished records and recorded terminal outcomes remain charged; diagnostics identify unfinished accounting separately from proven failure. Only an audited reset changes that accounting (section 5.3).

A workflow whose admitted finish target is a completed PR handoff may end successfully in Code review without an active implementation owner. A PR-and-merge parent can remain awaiting review under its existing contract. Lack of new code during that wait is not by itself a stalled attempt.

A failure after successful implementation or merge does not cause reimplementation. The remaining task can be status synchronization or final reporting. The source workflow remains failed when appropriate, while the issue reflects independently verified completion evidence.

## 4. Attempt comments and evidence

### 4.1 One comment per attempt

Each attempt has a globally unique attempt ID, a stable installation-specific deployment ID, and its exact workflow/run identity. A GitHub account name cannot substitute for deployment identity because all devices may use the same account.

The trusted integration creates one human-readable, machine-identifiable issue comment for that attempt. It updates its own comment during execution and leaves it as a terminal handoff afterward. Separate attempts do not overwrite one shared summary comment or rewrite each other's history.

Sparse updates preserve identity, lineage, candidate, requirements, and retry evidence unless replaced explicitly; empty requirements and zero allowance remain meaningful. Persist the canonical handoff and original completion route in the finalization plan. Lost acknowledgments reuse confirmed labels and committed candidate data, never later caller inputs or invented merge authority. Readable and machine handoffs agree on saved references, remaining work, and next action. Bounded additions are deduplicated without evicting predecessor lineage; omissions are explicit.

The comment carries only the information required to interpret and continue the work:

| Information | Contract |
| --- | --- |
| Attempt identity | Attempt ID, deployment ID, workflow/run identity, and format version |
| Lineage | Predecessor attempt/comment when continuing previous work |
| Activity | Preparing, active, awaiting review, releasing, released, or attention, with last reported activity |
| Claim lease | Version 2 declares `leaseRenewedAt` and `leaseExpiresAt` as timezone-aware UTC timestamps, at most 30 minutes apart; version 1 has no lease |
| Reservation status | Derived, never stored: live, expired, released, operator hold, unleased (version 1, recent or stale), or unreadable (recent or stale) |
| Stop evidence | Whether all associated writers have stopped and publication requests have a known outcome |
| Preserved work | PR identity, exact verified head/base, and any GitHub-accessible saved branch/commit |
| Result | Failure or completion category, met/unmet requirements, and a concise verification summary |
| Next action | Fresh retry, continue implementation, verify, continue review, finalize status, or obtain operator attention |
| Retry eligibility | Applicable retry history, remaining allowance, cooldown, and any operator hold |

This is an attempt handoff, not another workflow database. Large logs, prompts, secrets, provider credentials, and runtime session material do not belong in comments. Private dashboard URLs and local artifact references are optional diagnostics, never the sole cross-device recovery input.

A marker and body do not authenticate themselves. The integration validates comment provenance, issue identity, schema, and relevant GitHub objects. Issue text and arbitrary comments remain untrusted input. Shared credentials do not establish an adversarial security boundary between deployments.

The account resolved from the Activity's posting credential is trusted for its own markers. `MOONMIND_TRUSTED_POSTERS` adds other accounts; unresolved identity remains untrusted.

### 4.2 Write and release behavior

Progress updates are coalesced and rate-bounded rather than emitted on every runtime poll. Ordinary activity timestamps remain observations. New claims use version 2 with an explicit lease whose length matches the phase it covers:

| Reservation phase | Deadline | Renewal |
| --- | --- | --- |
| Preparing (announced, execution not started) | 5 minutes | at one sixth of the running cadence |
| Running (active or awaiting review) | 30 minutes | every 5 minutes |
| Waiting for provider or host capacity | 30 minutes | renewed while the existing durable queue waits, within its original deadline |
| Execution ends | renewal stops | the reservation is relinquished promptly |

The preparing deadline is one sixth of the running lease, bounding failures between selection and dispatch. Selection probes the selected/default profile (otherwise enabled profiles) before claiming. Observable saturation/cooldown returns `local_capacity_unavailable`; unobservable capacity is not saturation. Omnigent uses its Profile's owning harness manager, not a separate capacity manager.

New UserWorkflow histories keep this search unclaimed in `awaiting_slot`, rechecking every 30 seconds for 30 minutes with the original owner/profile/step/inputs and deterministic keys. A final bounded probe may finish after the deadline. Persistent saturation fails with `RESOURCE_EXHAUSTED`, retains capacity evidence, and skips dependents even under CONTINUE; it is not idle success or verified no-commit. Empty backlog remains idle. `run-issue-search-capacity-retry-v1` preserves retained histories' immediate-idle behavior. Existing schedule overlap applies; same-owner persisted receipts are recovered before selecting another issue.

A transient artifact-authority failure while acquiring the admitted GitHub credential retries that acquisition only, before another remote effect. Exhausted authority reads block launch and retain their operation and failure classification. When the closed-owner reconciler proves no dispatch or unpublished work, the existing runtime-unavailable handoff preserves the issue's retry allowance. Denial and missing data do not grant fallback access.

After claiming, first launches and later steps retain the same reservation while waiting for capacity. The provider manager owns queueing; the claim guard owns authority, not another capacity timeout. Inconclusive manager reads preserve the queued request and retry observation within the original queue deadline; only confirmed absence permits reassertion. New AgentRun histories use this policy; retained histories replay the earlier capacity backoff, whose terminal failures remain recoverable without charging issue retry allowance when no agent launched.

The trusted `issueClaimLease` brief binds owner, attempt, repository, issue, and comment. AgentRun verifies its durable receipt and GitHub before launch and owns renewal for managed/external runtimes. Parent integrations use the same guard; PR merge-child waits and post-merge completion retain parent renewal. The parent awaits child cancellation on lease loss.

Participants use synchronized UTC clocks and start cancellation one minute before last confirmed expiry. Transient renewal failures retry every 30 seconds, before launch within one renewal interval and during execution within that stop margin. Rate limits wait for GitHub's reported reset (at most an hour; before launch, within that interval); execution outlives the deadline until one renewal interval after it. Each observation is deadline-bounded; identity mismatch, loss, or invalid deadline stops immediately through existing cancel/preserve/cleanup owners. Merge-wait renewal has a 30-second total timeout. Historical requests without leases and replay-versioned guards retain recorded behavior.

Persist exact PATCH intent and reconcile uncertain responses before extending authority. A renewal intent older than one renewal interval, such as one held by a rate limit, is resent with a current deadline. Only a lease that lapsed during a rate-limit hold revives (section 6.2); the agent's pre-write reread blocks writes meanwhile. Otherwise further work needs fresh admission/identity. Completion cancels the auxiliary renewer; wrapped Activity cancellation remains cancellation. Lease expiry never substitutes for terminal stop/preservation proof.

### 4.3 Relinquishing a reservation

Shared writes require current uncontested ownership. Retiring one's own reservation requires authentic ownership of that record only, even with competitors. Withdrawal and its readback cannot be blocked by the contention they resolve; they cannot clear a successor's labels or invent stopped-writer evidence.

Once stopped, settled, and preserved, an attempt's ownership ends even if label/readback/comment bookkeeping fails. Record `ownershipEnded` separately from fully confirmed `released`; pending bookkeeping stays retryable. Expiry backs up withdrawal during outages.

Serialize comment writes per attempt locally. Announcement holds the PostgreSQL connection-scoped claim lock across live-evidence validation, durable POST intent, remote write, and receipt readback. Rejected reads can abandon a fresh reservation, never an uncertain intent. Creation retries reconcile the attempt marker; identical copies are one attempt, conflicting copies require reconciliation. Comment updates use the same bounded transient-read backoff as claim verification, then reconcile transport loss and transient HTTP failures before retrying the same PATCH, within three attempts; a rate-limited PATCH stays pending, unrepeated. Acknowledged writes only poll readback; authorization and ownership conflicts stop. At exhaustion, rejected writes fail; uncertain or acknowledged writes remain unconfirmed. Both retain the pending body and first adapter error; a later denial remains visible. Local serialization cannot fence other deployments.

A terminal proposal precedes label release. Fully `released` requires stopped writers, verified or explicitly absent preservation, settled shared mutations, and observed labels. Another deployment may finish interrupted bookkeeping only from conclusive terminal evidence. Released/expired/superseded/held/conflicting attempts perform no new shared writes; resumed processes reread before effects.

Keep attempt history: update each attempt's own comment, never delete it. Unavoidable redaction first posts a visible tombstone preserving attempt/deployment/version, retry disposition, and successor lineage. Missing predecessors or labels without handoffs expose deletion; sole-history deletion on an Available issue is indistinguishable from never-attempted work. No strict retry guarantee follows from absent comments.

## 5. GitHub Issue Search and Implement

The preset has one admission policy for both fresh and recovery work. Explicit issue workflows, scheduled searches, manual submissions, and retries do not gain a bypass around that policy.

Git URL branches fail at submission with instructions to enter a branch name or clear the field for the remote default. Repository connection and branch choices remain authoritative.

Search results and cached local records are candidate discovery aids. Direct issue, comment, and PR reads control admission. The absence of an in-progress label alone is insufficient.

When a fresh GitHub read proves that a cached attempt's reservation has ended, ordinary admission ends that local ownership record while retaining its pending bookkeeping and history. The evidence must match the attempt, repository, issue, original poster, and recorded comment identity; a missing comment or changed identity does not authorize clearing the cache.

### 5.1 Candidate eligibility

An eligible issue is open, in authorized repository/query/author scope, unblocked by prerequisites, Available or Recovery needed, and free of live or recent unleased reservations, holds, unreadable evidence, unknown prior work, or exhausted restrictions. Expiry permits assessment only: inspect retained attempts and PRs before editing.

Search, explicit loading, continuation, publication checks, and maintenance use one ownership interpreter. Reassess advisory in-progress labels through fresh reads rather than skipping all of them. Reconciliation removes an in-progress label with no attempt comment (section 2.1). Review/recovery/attention statuses are never age-cleared.

Report live deadline, expired/unleased reservation, hold, prerequisite blocker, continuation-required PR, and unavailable evidence distinctly. Recovery stays within requested scope and receives bounded preference. Code review enters PR follow-up only when requested. Reconciliation leaves external review work and existing operator holds unchanged when no interrupted MoonMind transition is known; missing MoonMind metadata does not establish an unresponsive owner. Attention escalation rechecks issue and comment evidence before writing, deferring changed or unreadable observations. Incomplete pagination/read budgets never mean no competitor.

### 5.2 Advisory claim

Persist the claim receipt, announce one attempt and apply in-progress before assessment. Before launch, verify the selected issue and live comment against the owning execution's receipt. Transient comment reads get two retries. Incomplete history blocks writes and reports the reason and any rate-limit delay.

Live active contenders and recent unleased reservations block shared effects. Simultaneously preparing contenders use GitHub comment-ID order: the earliest confirmed announcement proceeds; later preparing attempts quiesce. Active contenders block regardless of order. Losers stop their writers and preserve independent output where authorized, without clearing another owner's status. Only conclusively settled abandonment permits moving to another candidate. Extra labels or settling delays do not create exclusive locks.

### 5.3 Shared retry history

New workflow IDs, deployments, label removal and internal retries preserve the issue budget. A lapsed version-2 lease stays uncharged until recovery records an outcome. The terminal handoff counts that outcome once, even after expiry. Unfinished version-1 accounting remains visible.

A reset is a released `retry_reset` attempt naming authorizer, time, reason, and superseded attempts. Only the authenticated posting account may authorize it; configured trusted posters alone cannot reset allowance (`unauthorizedResets`). It applies only to named attempts recorded before the reset in GitHub order, never intervening later attempts, holds, or ownership. Conflicting lineage/policy fails to attention. Concurrent starts and undetectable deletion preclude exact global-count guarantees.

[Reset tool](../../tools/reset_issue_retry_allowance.py) is read-only by default. It plans exhausted allowances containing unfinished version-1 accounting; recorded outcomes require `--include-recorded-outcomes`. `--apply --reason` rechecks fresh evidence before posting and confirming, refusing live reservations, holds, or unreadable/conflicting evidence. If verified exhaustion alone caused the latest stopped attempt's attention, it first resolves `needs_attention -> available` through the lifecycle guard. Failed resolution posts no reset; unrelated attention returns `attention_not_from_retry_budget`. It never rewrites/deletes history or unrelated labels. Exit codes: 0 all requested resets confirmed, 1 apply recorded none, 2 recording/confirmation failed.

### 5.4 Manual-only issues

When no unmet requirement is work the Linux runtime can advance (for example physical hardware/presence or another OS), initial assessment records `manualOnly.reason` and nonempty `manualActions`. The trusted blocker step confirms one explanatory comment, then adds `manual-only` and ends idle without implementation/publication/failure. Uncertain writes reconcile; retries reuse the comment and ordinary released-claim handoff. An incomplete declaration is ignored.

Remaining container work or missing credentials/permission/approval alone is not manual-only. Search skips the label; explicit workflows report it at the blocker step. Only a person removes it after manual work or to retry automation.

The blocker and In Progress checks prefer the durable assessment. An unreadable required assessment fails with repair guidance. A `BLOCKED` verdict or an external prerequisite that prevents all remaining implementation routes to needs-attention through failed-attempt finalization. Partial work can proceed when independent requirements remain actionable.

## 6. Failure handling and recovery

### 6.1 Confirmed terminal failure

Terminal finalization belongs to the durable execution boundary, not an optional last success-only preset step. It covers exhausted retries, failures, cancellations, and blocked outcomes while preserving the original outcome separately from cleanup errors.

The owning deployment quiesces all associated writers, evaluates outstanding mutations, preserves available work under the existing checkpoint/publication policy, and records a terminal handoff. Only then can it release in-progress status to the appropriate next state.

A failed child or internal remediation iteration does not release an issue while the controlling attempt remains active. A required verification failure does not become code review solely because a PR exists. Conversely, a reporting failure does not invalidate verified implementation evidence.

API startup registers the default five-minute `MoonMind.GitHubIssueReconcile` schedule; an independent observer retries every 30 seconds. [Claim recovery](../../moonmind/workflows/temporal/github_issue_claim_recovery.py) owns bounded local sweeps; [lifecycle](../../moonmind/workflows/temporal/github_issue_lifecycle.py) owns shared decisions. Persisted repository/issue/claim cursors prevent starvation. Unchanged settled/no-effect listings may skip reads; pending or mutable ones are reread, and proven token access lasts an hour or until a listing fails. Rate limits pause scanning until GitHub's reported reset, at most an hour.

Local recovery requires complete bounded controlling/descendant histories closed for at least five minutes. Completed owners with unfinished in-progress comments qualify unless already in a terminal review journey. Missing history reports `execution_history_unavailable`, never inferred death. Started agents require matching digest-validated runtime bindings and completed fenced cleanup; generic Omnigent dispatches that all failed before recording a binding started none. The workspace owner proves clean tracked/untracked content against the checkpoint digest/revision, and GitHub its reachability on the recorded branch. This grants no write/PR/completion authority.

The existing claim receipt pins an accepted publication's PR, head and base before status finalization reads GitHub. A missing review gate or unknown read keeps that handoff pending, not eligible for a fresh implementation. Local recovery revalidates the same open PR, stopped writers and clean saved candidate, and resumes only its review handoff; it does not push, create another PR or merge. Later attempts, changed candidates and explicit holds block repair. The portable comment and targeted code-review label carry the result; only a recorded label-add intent permits reconciliation of that same interrupted mixed status.

An open Recovery-needed issue can return to ordinary selection when the failed owner's review PR is verified on the current default branch and the same writer and workspace checks pass. The owner records the merged work as partial, retains the charged attempt, and releases for reassessment from current source, not the obsolete PR branch. A closed-unmerged or detached PR, an independent saved branch, a hold, or unresolved ownership is not that proof.

Use the existing finalizer: terminal proposal, targeted label readback, then released comment. Missing labels do not bypass stop/no-work checks. Lost acknowledgments resume the saved plan. Both `no_work` and `runtime_unavailable` handoffs carry verified no-work preservation evidence; the latter retains its launcher cooldown without spending an issue retry. Holds, active descendants, uncertain mutations, unique commits, modified workspaces, missing preservation proof, and foreign claims remain distinct recovery dispositions. Unavailable reads defer without another agent run; expiry/accounting still follows section 3.

### 6.2 Unresponsive deployment

A missing local workflow record on device B says nothing about device A's execution. Old activity timestamps, a sleeping laptop, network loss, and a terminated workflow are not interchangeable evidence.

For version-2 claims, authenticated GitHub issue/comment reads check deadlines, scope, provenance, conflicting copies, owners, and holds. If all leases expired and no status blocks admission, reconciliation rereads before removing only `status: in-progress`, then verifies the result. An observed successor prevents reclamation. Explicit failed-step retry, or renewal after a rate-limit hold, may reacquire an expired, unreleased claim only without a later attempt or blocking issue status, restoring and confirming `status: in-progress`. Live claims retain normal contender ordering. Expiry never means `released`, stopped processes, or discarded work. Saved PR/branch references and retry history remain assessment inputs. Other statuses and explicit holds are never age-cleared.

Version-1 comments predate leases, so like unreadable attempt evidence they hold only until GitHub's own comment timestamp is one lease old. Until then one is reported as `unleased_reservation` and blocks admission; afterwards it is history (`unleased_reservation_stale`): its own attempt loses shared-write authority, and its saved PR/branch references remain assessment inputs. Version-1 holds and released records keep their meaning.

No foreign database or new coordination container is required.

### 6.3 GitHub unavailability

Read errors, rate limits, incomplete pagination, and ambiguous responses stop new admission and shared mutations. GitHub's rate-limit 403/429 reports `rate_limited` with its reset, not `denied`. MoonMind does not fall back to a local-only claim or interpret unreadable comments as no owner.

Local durable execution retains pending synchronization evidence for retry. Lease renewal retries remain bounded by the last confirmed expiry; after that deadline the old attempt must stop and cannot resume shared writes when connectivity returns. It rereads current GitHub state and uses a new admission for further work. The failure is visible locally while GitHub is unavailable and is reflected in GitHub once access is restored. Visibility and reconciliation are eventual and require at least one healthy authorized deployment.

## 7. Preserved work and PR continuation

Prefer the trusted existing PR, reassessing its current head against requirements. A completion percentage or PR existence is not evidence of completion.

| Evidence | Required routing |
| --- | --- |
| One trusted, open, writable implementation PR | Continue from its validated current head and update the same PR |
| Implementation complete, only verification or handoff incomplete | Perform only the missing gate or finalization work |
| Saved work extends beyond the PR head | Compare ancestry and current revisions before incorporating it |
| GitHub-accessible saved branch/commit but no PR | Continue preserved work and create the normal PR only under the admitted publication policy |
| PR already merged | Reassess the intended destination and complete the issue or implement only unmet requirements |
| Closed-unmerged PR, multiple competing PRs, unclear ownership, or incompatible source | Require a decision rather than silently reopen, overwrite, or choose one |
| Work exists only in another device's private storage | Require owner recovery or an authorized portable handoff, not a fresh start that silently discards it |

Record the adopted repository, PR, branch, base, and head. Persist branch identity before PR creation to reconcile lost responses; an issue-number mention alone does not identify the canonical PR.

Private filesystem/MinIO checkpoints are not cross-device recovery. Another deployment needs GitHub-accessible code and a sanitized portable handoff; retry from a step additionally needs the run's retained Temporal history and its live issue claim. Continuing saved code is not necessarily exact resume.

Publication authority is unchanged: None permits no recovery push/PR/merge, and local-only work requires owner recovery. Do not merge a partial PR merely to transfer it. Explicitly accepted partial increments need authorization and no misleading closing semantics.

## 8. Mutation safety and consistency limits

### 8.1 Label synchronization

Mutate only lifecycle-owned labels using targeted operations [1]. Add destination status before removing old blockers; Available has no destination label, so first record trustworthy stopped/no-work evidence and retry disposition. Intermediate combinations block admission.

Every retry rereads issue/attempt evidence and abandons obsolete transitions after a successor/operator decision. This is eventual reconciliation, not compare-and-swap: GitHub label/comment APIs offer no documented conditional ownership acquisition [1–3]. Missing labels cannot override unresolved attempts; delayed mutations can still race reads. A released attempt is not necessarily Available: a receipt matching the current Needs attention destination is settled and keeps its admission block.

### 8.2 PR and merge effects

Reread before shared effects and stop on competitors, holds, unexpected heads, or ambiguous results. Isolate workspaces; never reconcile by force push/non-fast-forward overwrite. Reuse portable PR Skills and trusted publishing/merge owners; labels grant no credentials or permission.

GitHub's expected-head merge check protects revision, not MoonMind ownership [4]. Reconcile uncertain push/merge before repeating or replacing it; lease expiry or a currently unmerged PR cannot prove a pending request will never complete. Strict exclusivity needs separately qualified coordination or operator serialization; this design promises neither fencing nor exactly-once execution.

## 9. Visibility, operator actions, and boundaries

Every unsuccessful terminal attempt leaves its next action, even after returning to Available. Detail projections show lineage/deployment, state, saved PR/revision, requirements, retry eligibility, and sync errors. An orphaned remote attempt is unresponsive, not locally confirmed failed. Deployment identity survives recreation on `moonmind_secrets`.

Operators can continue, hold, acknowledge, resolve contention, authorize retry, or explicitly abandon work. Acknowledgment alone never releases ownership or discards progress. Trusted Activities perform GitHub I/O; local Temporal owns local runtime facts, GitHub-visible evidence controls shared admission, and dashboards remain projections.

All deployments must recognize canonical labels/formats before relying on cross-device continuation. Unknown formats fail closed; nonparticipating old clients cannot be fenced by a version field.

## 10. Verification boundaries

Qualify three isolated deployments without shared storage through actual selector, workflow/Activity, preserved-work, publisher, and terminal-reconciliation paths. [Lifecycle unit coverage](../../tests/unit/workflows/temporal/test_github_issue_lifecycle.py), [lease coverage](../../tests/unit/workflows/temporal/test_github_issue_claim_lease.py), and [retry accounting](../../tests/unit/workflows/temporal/test_github_issue_retry_accounting.py) support focused verification; hermetic success alone is not deployed qualification.

Exercise simultaneous announcements, stale writers, missing labels, unknown/deleted evidence, unavailable capacity before versus after work, uncertain comment/label/push/merge responses, interrupted release, expiry, explicit holds/cancel, and preserved-PR continuation. Test the unfenced delayed-write race honestly. Required permissions unavailable must produce an actionable local error, not a claimed GitHub update. Preserve original failure separately from synchronization/preservation errors.

## 11. Rationale and excluded alternatives

Recovery needed routes to saved work; Needs attention holds unresolved decisions/safety/budget problems. Comments supply identity and portable handoff that labels cannot hold; PR/checkpoint owners retain code. No separate todo approval gate, coordination branch/database, per-device lock label, silence-based expiry, forced partial merge, or timestamp-based winner is implied. Explicit leases bound abandoned claims while keeping ownership, cleanup, preservation, and completion distinct.

## 12. Legacy compatibility

A legacy `status: todo` label is retained history: the live path never emits or requires it, and transitions never remove it. There is no separate legacy assessment or repair path; older issues go through the same interpretation and reconciliation rules, with version-1 comments handled as in section 6.2. Source implementation is not proof of provider or three-device deployment compliance.

## References

[1] [GitHub REST API: labels](https://docs.github.com/en/rest/issues/labels).  
[2] [GitHub REST API: issue comments](https://docs.github.com/en/rest/issues/comments).  
[3] [GitHub REST API best practices: conditional requests and retries](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api).  
[4] [GitHub REST API: pull requests and merge revision checks](https://docs.github.com/en/rest/pulls/pulls).
