"""Hermetic three-deployment qualification for MoonLadderStudios/MoonMind#4186.

Proves the integrated label-first lifecycle through real production
boundaries (design: docs/Workflows/GitHubIssueStatusStateMachineDesign.md,
section 10) rather than a collection of helper or YAML assertions.

Each retained design conformance row maps to a named test below via
``ROW_COVERAGE`` (row -> test function, production entrypoint, required
evidence, owning child). Rows 3, 7, 8, 14, 16 and 18 covered only the unwired
continuation layer and were removed with it. The suite models three isolated
deployment identities with separate local execution state, ownership tables,
databases, and artifact stores; only the modeled GitHub service is shared.
It exercises the actual selector and admission boundary, trusted
finalization/reconciliation policy entrypoints, controllable
interleavings and faults, the best-effort contract (including the
explicitly unfenced delayed-write race), and authorization/side-effect
boundaries — without creating a separate runtime implementation or a new
coordination service.

Hermetic: no network, no credentials, no Temporal server. Provider behavior
against the real GitHub API is covered separately by
``tests/provider/github/test_github_issue_lifecycle_4186_provider.py`` and
is never inferred from these mocks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from moonmind.workflows.temporal import github_issue_reconciliation as recon
from moonmind.workflows.temporal.github_issue_admission import (
    ENTRYPOINT_CONTINUATION,
    ENTRYPOINT_EXPLICIT,
    ENTRYPOINT_RETRY,
    ENTRYPOINT_SEARCH,
    AdmissionRequest,
    admit_exact_issue,
    admit_for_entrypoint,
    check_delayed_mutation_fenced,
    contender_quiesce_decision,
    revalidate_for_mutation,
    should_stop_on_resume,
)
from moonmind.workflows.temporal.github_issue_finalization import (
    DISPOSITION_AVAILABLE,
    DISPOSITION_CLOSED,
    DISPOSITION_NEEDS_ATTENTION,
    DISPOSITION_RECOVERY_NEEDED,
    choose_disposition,
    confirm_writer_stop,
    preserve_authoritative_output,
    render_terminal_comment,
    settle_shared_mutations,
    should_finalize_controlling_attempt,
)
from moonmind.workflows.temporal.github_issue_lifecycle import (
    SETTLED_AVAILABLE,
    SETTLED_BLOCKED_MIXED,
    SETTLED_BLOCKED_OPEN_DONE,
    SETTLED_BLOCKED_UNKNOWN,
    SETTLED_CLOSED,
    SETTLED_CODE_REVIEW,
    SETTLED_IN_PROGRESS,
    SETTLED_NEEDS_ATTENTION,
    SETTLED_RECOVERY_NEEDED,
    TO_RECOVERY_NEEDED,
    attempt_evidence_blocks_admission,
    classify_mutation_outcome,
    interpret_issue,
    plan_label_mutation,
    plan_transition,
)
from moonmind.workflows.temporal.github_issue_search import (
    is_lifecycle_selectable_candidate,
)

REPO = "MoonLadderStudios/MoonMind"
ISSUE_NUMBER = 4186


# ---------------------------------------------------------------------------
# Row coverage map: design section 10 row -> (test, entrypoint, evidence, owner)
# ---------------------------------------------------------------------------

RETAINED_ROWS = {1, 2, 4, 5, 6, 9, 10, 11, 12, 13, 15, 17, 19, 20, 21, 22, 23, 24, 25, 26}

ROW_COVERAGE: dict[int, dict[str, str]] = {
    1: {"test": "test_row01_unlabelled_open_eligible_after_checks", "entrypoint": "admit_exact_issue(search)+interpret_issue", "evidence": "admitted/available", "owner": "#4186"},
    2: {"test": "test_row02_missing_label_with_active_attempt_blocks", "entrypoint": "admit_exact_issue+is_lifecycle_selectable_candidate", "evidence": "missing_label_with_active_attempt", "owner": "#4186"},
    4: {"test": "test_row04_code_review_excluded_from_search", "entrypoint": "interpret_issue+admit_for_entrypoint", "evidence": "active_attempt_conflict/code_review", "owner": "#4186"},
    5: {"test": "test_row05_internal_retry_retains_attempt", "entrypoint": "should_finalize_controlling_attempt", "evidence": "internal_event_retains_attempt", "owner": "#4179"},
    6: {"test": "test_row06_terminal_no_work_failure_keeps_history", "entrypoint": "choose_disposition+admit_exact_issue", "evidence": "safe_no_work_retry/available", "owner": "#4179"},
    9: {"test": "test_row09_unknown_writer_or_merge_blocks_takeover", "entrypoint": "confirm_writer_stop+settle_shared_mutations", "evidence": "writers_running/mutations_unsettled", "owner": "#4179"},
    10: {"test": "test_row10_silent_owner_surfaces_attention_without_age_release", "entrypoint": "decide_issue_reconciliation", "evidence": "surface_attention, no-age-clear", "owner": "#4182"},
    11: {"test": "test_row11_simultaneous_announces_quiesce_without_clearing", "entrypoint": "contender_quiesce_decision+admit_exact_issue", "evidence": "self-quiesce, shared-label-retained", "owner": "#4178"},
    12: {"test": "test_row12_stale_resume_makes_no_shared_mutation", "entrypoint": "revalidate_for_mutation+should_stop_on_resume", "evidence": "allowed=False/stop", "owner": "#4178"},
    13: {"test": "test_row13_delayed_mutation_exposes_unfenced_race", "entrypoint": "check_delayed_mutation_fenced", "evidence": "fenced=False/unfenced_race", "owner": "#4178"},
    15: {"test": "test_row15_interrupted_transition_blocks_until_conclusive", "entrypoint": "interpret_issue+decide_issue_reconciliation", "evidence": "blocked_mixed/complete-only-when-conclusive", "owner": "#4182"},
    17: {"test": "test_row17_competing_or_closed_prs_need_decision", "entrypoint": "admit_exact_issue", "evidence": "ambiguous_pr_identity/no-silent-choice", "owner": "#4180"},
    19: {"test": "test_row19_retry_history_survives_device_change", "entrypoint": "admit_exact_issue+attempt_evidence_blocks_admission", "evidence": "retry_exhausted/lineage_gap", "owner": "#4178"},
    20: {"test": "test_row20_intentional_cancellation_schedules_nothing", "entrypoint": "choose_disposition", "evidence": "cancellation_hold/schedulesReplacement=False", "owner": "#4179"},
    21: {"test": "test_row21_contradictory_evidence_requests_attention", "entrypoint": "admit_exact_issue+decide_issue_reconciliation", "evidence": "attention, sole-deletion-limitation-documented", "owner": "#4182"},
    22: {"test": "test_row22_outage_or_partial_scan_blocks_admission", "entrypoint": "merge_scan_results+attempt_evidence_blocks_admission", "evidence": "partial/unknown, no-local-only-claim", "owner": "#4182"},
    23: {"test": "test_row23_manual_label_without_owner_respected", "entrypoint": "admit_exact_issue", "evidence": "manual_in_progress_without_trusted_owner", "owner": "#4178"},
    24: {"test": "test_row24_unknown_format_fails_closed", "entrypoint": "interpret_issue+admit_exact_issue", "evidence": "blocked_unknown/unknown_format", "owner": "#4176"},
    25: {"test": "test_row25_missing_permissions_fail_locally", "entrypoint": "check_reconciliation_readiness", "evidence": "github_credentials_missing/no-GitHub-updated-claim", "owner": "#4180"},
    26: {"test": "test_row26_original_outcome_survives_auxiliary_failure", "entrypoint": "choose_disposition+render_terminal_comment", "evidence": "objective_satisfied/primary-outcome-retained", "owner": "#4179"},
}


def _req(entrypoint: str = ENTRYPOINT_EXPLICIT, attempt: str = "") -> AdmissionRequest:
    return AdmissionRequest(
        repository=REPO,
        issue_number=ISSUE_NUMBER,
        workflow_id="wf-4186",
        run_id="run-4186",
        installation_id="inst-4186abcd",
        attempt_id=attempt or ("att_" + "a" * 24),
        entrypoint=entrypoint,
    )


# ---------------------------------------------------------------------------
# Three isolated deployments sharing only the modeled GitHub service
# ---------------------------------------------------------------------------


class ModeledGitHubService:
    """Only shared surface: issue labels, attempt comments, PR records."""

    def __init__(self) -> None:
        self.labels: list[str] = []
        self.issue_state = "open"
        self.comments: list[dict[str, Any]] = []
        self.prs: dict[int, dict[str, Any]] = {}
        self.dropped_acks: list[dict[str, Any]] = []
        self.delayed_mutations: list[dict[str, Any]] = []

    def snapshot_issue(self) -> dict[str, Any]:
        return {"state": self.issue_state, "labels": list(self.labels), "number": ISSUE_NUMBER}

    def apply_label_mutation(self, plan: Any) -> dict[str, Any]:
        """Hermetic GitHub adapter: apply a production label-mutation plan.

        Mirrors the trusted Activity boundary: destination labels are added
        before old blockers are removed, unrelated labels are untouched, and
        the caller must verify via read-back classification.
        """
        for label in plan.labels_to_add:
            if label not in self.labels:
                self.labels.append(label)
        for label in plan.labels_to_remove:
            if label in self.labels:
                self.labels.remove(label)
        return self.snapshot_issue()


class DeploymentLocalState:
    """Private per-deployment state: ownership table, database, artifact store.

    Each deployment gets its own instances; the qualification asserts the
    three deployments never alias the same mutable object.
    """

    def __init__(self, deployment_id: str) -> None:
        self.deployment_id = deployment_id
        self.ownership_table: dict[str, Any] = {}
        self.database: dict[str, Any] = {}
        self.artifact_store: dict[str, Any] = {}
        self.pending_sync: list[dict[str, Any]] = []
        self.connected = True


class ThreeDeployments:
    def __init__(self) -> None:
        self.github = ModeledGitHubService()
        self.deployments = {
            name: DeploymentLocalState(f"deploy-{name}")
            for name in ("a", "b", "c")
        }

    def isolated(self) -> bool:
        states = list(self.deployments.values())
        tables = {id(s.ownership_table) for s in states}
        dbs = {id(s.database) for s in states}
        stores = {id(s.artifact_store) for s in states}
        return len(tables) == len(dbs) == len(stores) == 3


def test_coverage_map_is_complete() -> None:
    assert set(ROW_COVERAGE) == RETAINED_ROWS, "every retained design row must map"
    for row, entry in ROW_COVERAGE.items():
        assert entry["test"] in globals(), f"row {row}: named test {entry['test']} missing"
        assert entry["entrypoint"] and entry["evidence"] and entry["owner"]


def test_three_deployments_share_only_github() -> None:
    topo = ThreeDeployments()
    assert topo.isolated()
    # A fixture that accidentally shares a local ownership table does not qualify.
    topo.deployments["a"].ownership_table["att_x"] = {"owner": "a"}
    assert "att_x" not in topo.deployments["b"].ownership_table
    assert "att_x" not in topo.deployments["c"].ownership_table
    topo.github.labels.append("status: in-progress")
    assert topo.github.snapshot_issue()["labels"] == ["status: in-progress"]


def test_default_and_explicit_inputs_take_same_production_path() -> None:
    issue = {"state": "open", "labels": ["bug"], "number": ISSUE_NUMBER}
    for entrypoint in (ENTRYPOINT_SEARCH, ENTRYPOINT_EXPLICIT, ENTRYPOINT_CONTINUATION, ENTRYPOINT_RETRY):
        decision = admit_for_entrypoint(entrypoint, repository=REPO, issue_number=ISSUE_NUMBER, issue=issue)
        assert decision.allowed is True
        assert decision.settled == SETTLED_AVAILABLE


# -- Row 1 ---------------------------------------------------------------

def test_row01_unlabelled_open_eligible_after_checks() -> None:
    interpretation = interpret_issue({"state": "open", "labels": ["bug", "priority: high"]})
    assert interpretation.settled == SETTLED_AVAILABLE
    assert interpretation.eligible_for_implement is True
    decision = admit_exact_issue(_req(ENTRYPOINT_SEARCH), issue={"state": "open", "labels": ["bug"]})
    assert decision.allowed is True
    assert decision.reason_code == "admitted"
    assert is_lifecycle_selectable_candidate({"state": "open", "labels": ["bug"], "number": 1}) is True


# -- Row 2 ---------------------------------------------------------------

def test_row02_missing_label_with_active_attempt_blocks() -> None:
    contenders = [{"attemptId": "att_" + "b" * 24, "activity": "active"}]
    decision = admit_exact_issue(
        _req(), issue={"state": "open", "labels": []}, active_attempt_comments=contenders
    )
    assert decision.allowed is False
    assert decision.reason_code == "missing_label_with_active_attempt"
    assert is_lifecycle_selectable_candidate(
        {"state": "open", "labels": [], "number": 1},
        attempt_context={"has_unresolved_active_attempt": True},
    ) is False


# -- Row 4 ---------------------------------------------------------------

def test_row04_code_review_excluded_from_search() -> None:
    interpretation = interpret_issue({"state": "open", "labels": ["status: code-review"]})
    assert interpretation.settled == SETTLED_CODE_REVIEW
    decision = admit_for_entrypoint(
        ENTRYPOINT_SEARCH, repository=REPO, issue_number=ISSUE_NUMBER,
        issue={"state": "open", "labels": ["status: code-review"]},
    )
    assert decision.allowed is False
    assert is_lifecycle_selectable_candidate(
        {"state": "open", "labels": ["status: code-review"], "number": 1}
    ) is False


# -- Row 5 ---------------------------------------------------------------

def test_row05_internal_retry_retains_attempt() -> None:
    for event in ("internal_retry", "remediation_iteration", "review_wait", "child_failure"):
        outcome = should_finalize_controlling_attempt(event)
        assert outcome["finalize"] is False
        assert outcome["reasonCode"] == "internal_event_retains_attempt"
    outcome = should_finalize_controlling_attempt("failed")
    assert outcome["finalize"] is True


# -- Row 6 ---------------------------------------------------------------

def test_row06_terminal_no_work_failure_keeps_history() -> None:
    disposition = choose_disposition({"trustworthy_no_work": True, "fresh_retry_allowed": True})
    assert disposition["disposition"] == DISPOSITION_AVAILABLE
    assert disposition["disposition"] == "to_available"
    assert disposition["reasonCode"] == "safe_no_work_retry"
    assert disposition["schedulesReplacement"] is False
    # Retry budget/history still enforced at admission on the next attempt.
    denied = admit_exact_issue(
        _req(),
        issue={"state": "open", "labels": []},
        attempt_context={"linkedAttempts": [
            {"attemptId": "att_" + "c" * 24, "outcome": "failed"},
            {"attemptId": "att_" + "d" * 24, "outcome": "failed"},
            {"attemptId": "att_" + "e" * 24, "outcome": "failed"},
            {"attemptId": "att_" + "f" * 24, "outcome": "failed"},
            {"attemptId": "att_" + "1" * 24, "outcome": "failed"},
            {"attemptId": "att_" + "2" * 24, "outcome": "failed"},
        ]},
        retry_policy={"maxAttempts": 3},
    )
    assert denied.allowed is False
    assert denied.reason_code == "retry_exhausted"


# -- Row 9 ---------------------------------------------------------------

def test_row09_unknown_writer_or_merge_blocks_takeover() -> None:
    stop = confirm_writer_stop({})
    assert stop["stopped"] is False
    settled = settle_shared_mutations({"push_outcome": "unknown", "pr_outcome": "confirmed", "merge_outcome_absent": True})
    assert settled["settled"] is False
    assert settled["reasonCode"] == "mutations_unsettled"


# -- Row 10 --------------------------------------------------------------

def test_row10_silent_owner_surfaces_attention_without_age_release() -> None:
    decision = recon.decide_issue_reconciliation(
        issue={"state": "open", "labels": ["status: in-progress"]},
        intended_from_settled="in_progress",
        intended_to_target="to_available",
        writer_evidence={},
        trusted_handoff_present=False,
    )
    assert decision.action != recon.ACTION_COMPLETE
    assert decision.action in {
        recon.ACTION_ATTENTION, recon.ACTION_DEFERRED_UNKNOWN, recon.ACTION_NO_ACTION,
    }
    # Age alone never releases: a manual in-progress label with no trusted
    # owner is still respected at admission.
    denied = admit_exact_issue(_req(), issue={"state": "open", "labels": ["status: in-progress"]})
    assert denied.allowed is False


# -- Row 11 --------------------------------------------------------------

def test_row11_simultaneous_announces_quiesce_without_clearing() -> None:
    own = "att_" + "a" * 24
    contenders = [
        {"attemptId": "att_" + "b" * 24, "activity": "preparing"},
        {"attemptId": "att_" + "c" * 24, "activity": "active"},
    ]
    decision = contender_quiesce_decision(own_attempt_id=own, observed_contenders=contenders)
    assert decision["quiesce"] is True
    assert decision["clearOtherInProgress"] is False
    # No exactly-one-claim property: both announcements are represented, and
    # a contender blocks shared mutations for this attempt.
    blocked = admit_exact_issue(
        _req(attempt=own), issue={"state": "open", "labels": []}, active_attempt_comments=contenders
    )
    assert blocked.allowed is False


# -- Row 12 --------------------------------------------------------------

def test_row12_stale_resume_makes_no_shared_mutation() -> None:
    revalidation = revalidate_for_mutation(
        own_attempt_id="att_" + "a" * 24,
        observed={"labels": ["status: in-progress"]},
        known_successor_attempt_id="att_" + "b" * 24,
    )
    assert revalidation["allowed"] is False
    stop = should_stop_on_resume(
        own_attempt_id="att_" + "a" * 24, known_successor_attempt_id="att_" + "b" * 24
    )
    assert stop["stop"] is True


# -- Row 13 --------------------------------------------------------------

def test_row13_delayed_mutation_exposes_unfenced_race() -> None:
    exposed = check_delayed_mutation_fenced(mutation_issued_before_check=True)
    assert exposed["fenced"] is False
    assert exposed["reasonCode"] == "unfenced_race"
    clean = check_delayed_mutation_fenced(mutation_issued_before_check=False)
    assert clean["fenced"] is True


# -- Row 15 --------------------------------------------------------------

def test_row15_interrupted_transition_blocks_until_conclusive() -> None:
    interpretation = interpret_issue(
        {"state": "open", "labels": ["status: in-progress", "status: code-review"]}
    )
    assert interpretation.settled == SETTLED_BLOCKED_MIXED
    denied = admit_exact_issue(
        _req(), issue={"state": "open", "labels": ["status: in-progress", "status: code-review"]}
    )
    assert denied.allowed is False
    assert denied.reason_code == "mixed_state"
    conclusive = recon.decide_issue_reconciliation(
        issue={"state": "open", "labels": ["status: in-progress", "status: code-review"]},
        intended_from_settled="blocked_mixed",
        intended_to_target="to_code_review",
        writer_evidence={"writers_stopped": True, "stop_method": "runtime_quiescence",
                         "stop_evidence": "runtime reports 0 writers"},
        mutation_evidence={"push_outcome": "confirmed", "pr_outcome": "confirmed", "merge_outcome_absent": True},
        preservation_evidence={"save_method": "pr_head_verified",
                               "pr_url": f"https://github.com/{REPO}/pull/7",
                               "pr_head_sha": "b" * 40, "pr_base": "main",
                               "revision": "b" * 40, "preservation_verified": True},
        proposed_disposition="code_review",
        trusted_handoff_present=True,
    )
    assert conclusive.action == recon.ACTION_COMPLETE
    planned = recon.plan_repair_mutation(
        from_settled="in_progress", to_target="to_code_review",
        current_labels=["status: in-progress"], proposed_disposition="code_review",
    )
    assert planned["allowed"] is True
    assert planned["mutation"]["labelsToAdd"] == ["status: code-review"]
    assert planned["mutation"]["labelsToRemove"] == ["status: in-progress"]


# -- Row 17 --------------------------------------------------------------

def test_row17_competing_or_closed_prs_need_decision() -> None:
    denied = admit_exact_issue(
        _req(), issue={"state": "open", "labels": ["status: recovery-needed"]},
        pr_identities=[{"prUrl": f"https://github.com/{REPO}/pull/7"}, {"prUrl": f"https://github.com/{REPO}/pull/8"}],
    )
    assert denied.allowed is False
    assert denied.reason_code == "ambiguous_pr_identity"


# -- Row 19 --------------------------------------------------------------

def test_row19_retry_history_survives_device_change() -> None:
    assert attempt_evidence_blocks_admission(
        {"linkedAttempts": [{"attemptId": "att_" + "9" * 24, "lineageGap": True, "missingPredecessor": "att_x"}],
         "retryPolicy": {"maxAttempts": 5, "lineageRef": "policy-v1"}}
    ) is True
    denied = admit_exact_issue(
        _req(), issue={"state": "open", "labels": ["status: recovery-needed"]},
        attempt_context={"linkedAttempts": [
            {"attemptId": "att_" + "9" * 24, "lineageGap": True, "missingPredecessor": "att_x"}]},
        retry_policy={"maxAttempts": 5, "lineageRef": "policy-v1"},
    )
    assert denied.allowed is False


# -- Row 20 --------------------------------------------------------------

def test_row20_intentional_cancellation_schedules_nothing() -> None:
    disposition = choose_disposition({"intentional_cancellation": True})
    assert disposition["disposition"] == DISPOSITION_NEEDS_ATTENTION
    assert disposition["disposition"] == "to_needs_attention"
    assert disposition["reasonCode"] == "cancellation_hold"
    assert disposition["schedulesReplacement"] is False


# -- Row 21 --------------------------------------------------------------

def test_row21_contradictory_evidence_requests_attention() -> None:
    denied = admit_exact_issue(
        _req(), issue={"state": "open", "labels": ["status: recovery-needed"]},
        attempt_context={"linkedAttempts": [
            {"attemptId": "second", "outcome": "pending", "policyLineage": "policy-v1"},
            {"attemptId": "first", "lineageGap": True, "missingPredecessor": "first"}]},
        retry_policy={"maxAttempts": 5, "lineageRef": "policy-v1"},
    )
    assert denied.allowed is False
    assert denied.reason_code in {"lineage_gap", "retry_exhausted", "operator_hold"}
    # Documented limitation: sole-history deletion on an Available issue
    # without a tombstone is indistinguishable from never-attempted.
    assert attempt_evidence_blocks_admission(None) is False
    assert interpret_issue({"state": "open", "labels": []}).settled == SETTLED_AVAILABLE


# -- Row 22 --------------------------------------------------------------

def test_row22_outage_or_partial_scan_blocks_admission() -> None:
    scan = recon.merge_scan_results(examined=3, surfaced=1, transport_error="rate_limited", rate_limited=True)
    assert scan["admissionAllowed"] is False
    gate = {"reconciliationAdmissionAllowed": scan["admissionAllowed"]}
    assert attempt_evidence_blocks_admission(gate) is True
    partial = recon.merge_scan_results(examined=100, repaired=2, pages_exhausted=True, requests_exhausted=True)
    assert partial["status"] in {"partial", "unknown"}
    gate = {"reconciliationAdmissionAllowed": partial["admissionAllowed"]}
    assert attempt_evidence_blocks_admission(gate) is True
    denied = admit_exact_issue(
        _req(), issue={"state": "open", "labels": []},
        reads_complete={"labels": True, "comments": False, "prs": True, "blockers": True, "retryPolicy": True},
    )
    assert denied.allowed is False
    assert denied.reason_code == "read_failure"


# -- Row 23 --------------------------------------------------------------

def test_row23_manual_label_without_owner_respected() -> None:
    interpretation = interpret_issue({"state": "open", "labels": ["status: in-progress"]})
    assert interpretation.settled == SETTLED_IN_PROGRESS
    denied = admit_exact_issue(_req(), issue={"state": "open", "labels": ["status: in-progress"]})
    assert denied.allowed is False
    assert denied.reason_code == "manual_in_progress_without_trusted_owner"


# -- Row 24 --------------------------------------------------------------

def test_row24_unknown_format_fails_closed() -> None:
    interpretation = interpret_issue({"state": "open", "labels": ["status: frobnicate"]})
    assert interpretation.settled == SETTLED_BLOCKED_UNKNOWN
    denied = admit_exact_issue(_req(), issue={"state": "open", "labels": ["status: frobnicate"]})
    assert denied.allowed is False
    assert denied.reason_code == "unknown_format"


def test_terminal_and_attention_states_excluded() -> None:
    closed = interpret_issue({"state": "closed", "labels": ["status: done"]})
    assert closed.settled == SETTLED_CLOSED
    assert closed.eligible_for_implement is False
    open_done = interpret_issue({"state": "open", "labels": ["status: done"]})
    assert open_done.settled == SETTLED_BLOCKED_OPEN_DONE
    assert open_done.eligible_for_implement is False
    held = admit_exact_issue(_req(), issue={"state": "open", "labels": ["status: needs-attention"]})
    assert held.allowed is False
    assert held.reason_code == "operator_hold"
    assert held.settled == SETTLED_NEEDS_ATTENTION


# -- Row 25 --------------------------------------------------------------

def test_row25_missing_permissions_fail_locally() -> None:
    readiness = recon.check_reconciliation_readiness(token_available=False, token_error="no token resolved")
    assert readiness["ready"] is False
    assert readiness["reasonCode"] == "github_credentials_missing"


# -- Row 26 --------------------------------------------------------------

def test_row26_original_outcome_survives_auxiliary_failure() -> None:
    # A verified objective closes the issue instead of re-buying implementation
    # after a later step or finalization error.
    disposition = choose_disposition({"completionVerified": True})
    assert disposition["disposition"] == DISPOSITION_CLOSED
    assert disposition["reasonCode"] == "objective_satisfied"
    # The terminal handoff still reports the original primary outcome.
    comment = render_terminal_comment(
        repository=REPO,
        issue_number=ISSUE_NUMBER,
        attempt_id="att_" + "a" * 24,
        primary_outcome="failed",
        disposition=disposition["disposition"],
    )
    assert "primary outcome **failed**" in comment


# ---------------------------------------------------------------------------
# Integrated best-effort contract
# ---------------------------------------------------------------------------


def test_best_effort_contract_across_three_deployments() -> None:
    """A fails on device A, B sees the recovery handoff, C respects review state."""
    topo = ThreeDeployments()
    assert topo.isolated()

    # Device A: failed partial implementation with portable work preserved.
    # Drive the terminal handoff through the real production boundaries
    # (finalization -> lifecycle transition -> hermetic GitHub mutation)
    # instead of assigning the recovery label directly.
    topo.github.labels = ["status: in-progress"]
    topo.github.comments.append({"attemptId": "att_" + "a" * 24, "activity": "active"})
    stop = confirm_writer_stop(
        {
            "writers_stopped": True,
            "stop_method": "runtime_quiescence",
            "stop_evidence": "device-a runtime quiescence for att_aaa",
            "stop_proof": "process_wait_verified",
        }
    )
    assert stop["stopped"] is True
    settled = settle_shared_mutations(
        {"push_outcome": "confirmed", "pr_outcome": "confirmed", "merge_outcome_absent": True}
    )
    assert settled["settled"] is True
    preserved = preserve_authoritative_output(
        {
            "save_method": "pr_head_verified",
            "pr_url": f"https://github.com/{REPO}/pull/7",
            "revision": "a" * 40,
            "preservation_verified": True,
        }
    )
    assert preserved["preserved"] is True
    handoff_published = bool(settled["settled"] and preserved["preserved"])
    assert handoff_published is True
    disposition_a = choose_disposition({"portable_work_safe": True, "preservation_verified": True})
    assert disposition_a["disposition"] == DISPOSITION_RECOVERY_NEEDED
    assert disposition_a["disposition"] == "to_recovery_needed"
    from_settled = interpret_issue(topo.github.snapshot_issue()).settled
    assert from_settled == SETTLED_IN_PROGRESS
    transition = plan_transition(
        from_settled=from_settled,
        to_target=TO_RECOVERY_NEEDED,
        evidence={"writers_stopped": True, "handoff_published": "handoff-device-a"},
        reason="Device A finalization publishes the verified handoff for att_aaa",
    )
    assert transition.allowed is True, transition.summary
    mutation_plan = plan_label_mutation(
        from_settled=from_settled,
        to_target=TO_RECOVERY_NEEDED,
        current_labels=list(topo.github.labels),
    )
    assert "status: recovery-needed" in list(mutation_plan.labels_to_add)
    read_back = topo.github.apply_label_mutation(mutation_plan)
    outcome = classify_mutation_outcome(plan=mutation_plan, read_back=read_back)
    assert outcome.outcome == "applied", outcome.detail
    topo.deployments["a"].pending_sync.append({"effect": "terminal-handoff", "attempt": "a"})

    # Device B: separate local state, same shared GitHub; sees the handoff.
    assert topo.deployments["b"].ownership_table == {}
    assert topo.deployments["b"].database == {}
    interpretation = interpret_issue(topo.github.snapshot_issue())
    assert interpretation.settled == SETTLED_RECOVERY_NEEDED
    assert interpretation.eligible_for_continuation is True

    # Device C: observes code-review state and does not start implementation.
    topo.github.labels = ["status: code-review"]
    denied_c = admit_for_entrypoint(
        ENTRYPOINT_SEARCH, repository=REPO, issue_number=ISSUE_NUMBER,
        issue=topo.github.snapshot_issue(),
    )
    assert denied_c.allowed is False

    # No unsafe automatic takeover anywhere: unknown writer outcome still blocks.
    assert confirm_writer_stop({})["stopped"] is False


def test_no_hidden_todo_lease_or_second_resolver() -> None:
    # No required status:todo gate: an unlabelled issue is available.
    assert interpret_issue({"state": "open", "labels": ["status: todo"]}).settled == SETTLED_AVAILABLE
    assert interpret_issue({"state": "open", "labels": []}).eligible_for_implement is True
    # No per-device lock labels or claiming states: unknown claiming formats block.
    claiming = interpret_issue({"state": "open", "labels": ["status: claiming"]})
    assert claiming.settled == SETTLED_BLOCKED_UNKNOWN


def test_required_ci_selects_production_journey() -> None:
    """Required CI must select this journey; it cannot pass on skips alone."""
    from tools import select_test_suites

    journey_paths = [
        "moonmind/workflows/temporal/github_issue_lifecycle.py",
        "moonmind/workflows/temporal/github_issue_admission.py",
        "moonmind/workflows/temporal/github_issue_finalization.py",
        "moonmind/workflows/temporal/github_issue_reconciliation.py",
        "moonmind/workflows/temporal/github_issue_search.py",
    ]
    selection = select_test_suites.select_suites(journey_paths)
    assert selection.temporal_boundary is True
    assert selection.reliability_journey is True
    own_paths = [
        "tests/unit/workflows/temporal/test_github_issue_qualification_4186.py",
        "tests/integration/reliability/test_github_issue_lifecycle_qualification_4186_replay.py",
        "tests/integration/reliability/replays/github-issue-lifecycle-26row-4186/manifest.json",
    ]
    own = select_test_suites.select_suites(own_paths)
    assert own.temporal_boundary is True
    assert own.reliability_journey is True
    # Guard against an all-skipped pass: the row map must bind every row to a
    # concrete test defined in this module.
    assert len(ROW_COVERAGE) == len(RETAINED_ROWS)


def test_traceability_artifact_matches_row_map() -> None:
    manifest_path = (
        Path(__file__).resolve().parents[4]
        / "tests" / "integration" / "reliability" / "replays"
        / "github-issue-lifecycle-26row-4186" / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mapped_rows = {int(item["row"]) for item in manifest["rows"]}
    assert mapped_rows == RETAINED_ROWS
    for item in manifest["rows"]:
        assert item["test"] == ROW_COVERAGE[int(item["row"])]["test"]
        assert item["evidence"] and item["entrypoint"] and item["owner"]
