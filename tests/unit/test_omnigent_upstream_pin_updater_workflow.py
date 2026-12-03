"""Security contracts for the omnigent upstream-pin updater workflow.

Source issue: MoonLadderStudios/MoonMind#3957.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/omnigent-upstream-pin-updater.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_updater_uses_minimum_permissions() -> None:
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    # Only the propose job (which opens the single candidate PR) escalates.
    assert workflow["jobs"]["plan"].get("permissions", workflow["permissions"]) == {
        "contents": "read",
        "actions": "read",
    }
    propose_permissions = workflow["jobs"]["propose"]["permissions"]
    assert propose_permissions["contents"] == "write"
    assert propose_permissions["pull-requests"] == "write"
    # Evidence download via `gh run download` needs the actions API.
    assert propose_permissions["actions"] == "read"


def test_updater_never_runs_fetched_code_or_production_secrets() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "OMNIGENT_API_TOKEN" not in raw
    assert "MOONMIND_OMNIGENT_ACTION_COMMAND" not in raw
    for match in re.finditer(r"secrets\.([A-Za-z_]+)", raw):
        assert match.group(0) == "secrets.GITHUB_TOKEN", match.group(0)
    assert "secrets.GITHUB_TOKEN" not in raw or "github.token" in raw
    # No piping fetched archives into a shell, no package installs from
    # upstream, no checkout of the upstream repository itself.
    assert "curl " not in raw or "| sh" not in raw
    assert "| sh" not in raw
    assert "| bash" not in raw
    assert "omnigent-ai/omnigent@" not in raw


def test_updater_passes_untrusted_tags_as_env_data() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "needs.plan.outputs.candidate_tag" in raw  # outputs + env only
    for step in (
        workflow_steps("propose", "Attach evidence artifacts to the branch"),
        workflow_steps("propose", "Open or update the single candidate PR"),
    ):
        assert "needs.plan.outputs.candidate_tag" not in step.get("run", ""), step.get("name")


def workflow_steps(job: str, name: str) -> dict:
    for step in _workflow()["jobs"][job]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"missing step {name!r} in job {job!r}")
