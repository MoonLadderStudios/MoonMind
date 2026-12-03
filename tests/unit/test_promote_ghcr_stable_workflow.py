from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "promote-ghcr-stable.yml"


def _load_workflow() -> dict:
    assert WORKFLOW_PATH.exists(), f"Missing workflow: {WORKFLOW_PATH}"
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _promote_step(name: str) -> dict:
    steps = _load_workflow()["jobs"]["promote"]["steps"]
    step = next((s for s in steps if s.get("name") == name), None)
    assert step is not None, f"Step {name!r} not found in promote job"
    return step


def test_promote_workflow_uses_minimal_permissions() -> None:
    workflow = _load_workflow()

    assert workflow["permissions"] == {
        "actions": "read",
        "contents": "read",
        "packages": "write",
    }


def test_promote_job_is_gated_by_required_reviewer_environment() -> None:
    # The ghcr-stable environment provides the required-reviewer guardrail so a
    # stable move cannot happen by accident.
    promote_job = _load_workflow()["jobs"]["promote"]
    assert promote_job["environment"] == "ghcr-stable"


def test_promote_routes_free_form_dispatch_inputs_through_env() -> None:
    step = _promote_step("Resolve source digest")
    run = step["run"]
    # Free-form dispatch inputs are routed through env vars so their values are
    # never re-parsed as shell during ${{ }} expansion (script-injection guard).
    assert step["env"]["SOURCE_TAG"] == "${{ inputs.source_tag }}"
    assert step["env"]["EXPECTED_DIGEST"] == "${{ inputs.expected_digest }}"
    assert "${{ inputs.source_tag }}" not in run
    assert "${{ inputs.expected_digest }}" not in run
