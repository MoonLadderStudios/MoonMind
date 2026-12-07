from __future__ import annotations

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "alembic-migration-gate.yml"


def test_migration_gate_keeps_its_branch_protection_check_name() -> None:
    # Branch protection requires the standalone `migration-gate` context
    # (docs/Development/BackendTestSelection.md); renaming the job leaves every
    # pull request waiting for a check that never reports.
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))

    assert "migration-gate" in workflow["jobs"]
