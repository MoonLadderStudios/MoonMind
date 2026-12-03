from __future__ import annotations

from pathlib import Path

import yaml

from moonmind.omnigent.live_verification_health import REQUIRED_LIVE_MATRIX_MODES

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/omnigent-live-conformance.yml"


def test_live_conformance_runs_every_mode_readiness_requires() -> None:
    # Readiness waits for every mode it requires, so the matrix must run them.
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = workflow["jobs"]["live-matrix"]

    assert tuple(job["strategy"]["matrix"]["mode"]) == REQUIRED_LIVE_MATRIX_MODES
