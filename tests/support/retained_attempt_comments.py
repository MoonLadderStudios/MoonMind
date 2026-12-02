"""Build retained-format (singular marker) GitHub attempt comments for tests.

MoonMind no longer writes this format, but open issues may still carry it and
``github_issue_attempt`` keeps the reader. Tests use this fixture to produce
the comment shape that reader accepts.
"""

from __future__ import annotations

import json
from typing import Any

from moonmind.workflows.temporal.github_issue_attempt import (
    ATTEMPT_COMMENT_FORMAT_VERSION,
    ATTEMPT_MARKER_PREFIX,
)


def retained_attempt_metadata(
    *,
    attempt_id: str,
    deployment_id: str = "deploy-a",
    repository: str = "o/r",
    issue_number: int = 1,
    workflow_id: str = "wf-1",
    run_id: str = "run-1",
    activity: str = "active",
    outcome: str = "pending",
    next_action: str = "continue-implementation",
    writers_stopped: bool = False,
    update_seq: int = 1,
    predecessor_attempt_id: str = "",
    stop_evidence: str = "",
    pending_disposition: str = "",
    pr_url: str = "",
    pr_head_sha: str = "",
    pr_base: str = "",
    met_requirements: tuple[str, ...] = (),
    remaining_requirements: tuple[str, ...] = (),
    policy_lineage: str = "",
    local_workflow_ref: str = "",
) -> dict[str, Any]:
    """Return the metadata block the retained writer serialized."""
    metadata: dict[str, Any] = {
        "formatVersion": ATTEMPT_COMMENT_FORMAT_VERSION,
        "attemptId": attempt_id,
        "deploymentId": deployment_id,
        "repository": repository,
        "issueNumber": issue_number,
        "workflowId": workflow_id,
        "runId": run_id,
        "activity": activity,
        "lastReport": "",
        "updateSeq": update_seq,
        "writersStopped": writers_stopped,
        "pendingDisposition": pending_disposition,
        "outcome": outcome,
        "metRequirements": list(met_requirements),
        "remainingRequirements": list(remaining_requirements),
        "verificationSummary": "",
        "nextAction": next_action,
        "retryHistory": {
            "failedAttempts": [],
            "noProgressAttempts": [],
            "internalRetries": 0,
            "cooldownUntil": "",
            "operatorHold": False,
            "policyLineage": policy_lineage,
        },
    }
    if predecessor_attempt_id:
        metadata["predecessorAttemptId"] = predecessor_attempt_id
    if stop_evidence:
        metadata["stopEvidence"] = stop_evidence
    if pr_url:
        metadata["preservedWork"] = {
            "prUrl": pr_url,
            "prHeadSha": pr_head_sha,
            "prBase": pr_base,
        }
    if local_workflow_ref:
        metadata["localWorkflowRef"] = local_workflow_ref
    return metadata


def retained_attempt_comment(**fields: Any) -> str:
    """Return a retained-format comment body carrying ``retained_attempt_metadata``."""
    metadata = retained_attempt_metadata(**fields)
    return (
        f"{ATTEMPT_MARKER_PREFIX} {metadata['attemptId']} v1 -->\n"
        f"## MoonMind attempt `{metadata['attemptId']}` — {metadata['activity']}\n\n"
        f"<!-- {ATTEMPT_COMMENT_FORMAT_VERSION} metadata (machine-readable, do not edit) -->\n"
        f"```json\n{json.dumps(metadata, indent=2, sort_keys=True)}\n```\n"
    )
