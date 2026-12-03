"""The scheduled concurrency-qualification jobs supply what their layers need.

Source issue: MoonLadderStudios/MoonMind#3885.

A layer whose job passes only part of its owning tests' environment is a
documented invocation that can never produce a row: the runner admits the
layer, the owning test fails on its own configuration, and the record carries a
``failed`` concurrency row for what was really a missing variable. These
assertions bind each job's env block and recorded layers to the constants the
production code reads, so they change only when that code does.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from moonmind.omnigent.concurrency_qualification import (
    EXACT_DOCKER_REQUIRED_ENV,
    PROTECTED_LIVE_REQUIRED_ENV,
    REQUIRED_QUALIFICATION_LAYERS,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/omnigent-concurrency-qualification.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _run_step(job: str, name: str) -> dict:
    return next(
        step
        for step in _workflow()["jobs"][job]["steps"]
        if step.get("name") == name
    )


def test_the_protected_live_job_supplies_every_value_its_owner_requires() -> None:
    """The owning test hard-requires these and fails rather than skips.

    A GitHub ``environment:`` cannot inject them into the test process, so the
    job has to pass each one explicitly.
    """

    step = _run_step("protected-live", "Run the bounded protected-live concurrency rows")

    for name in PROTECTED_LIVE_REQUIRED_ENV:
        assert name in step["env"], f"the protected-live job never passes {name}"
        assert str(step["env"][name]).strip(), f"{name} is wired to nothing"


def test_the_exact_image_job_supplies_every_value_its_owner_requires() -> None:
    """A launched container is only an execution once it has registered.

    The owning test proves that boundary through the production registration
    authority, which needs the control-plane endpoint, its token and the owner
    it must match. A job that passes only the host-facing endpoint would admit
    the layer and then fail inside it.
    """

    step = _run_step("exact-docker", "Run the exact-image concurrency rows")

    for name in EXACT_DOCKER_REQUIRED_ENV:
        assert name in step["env"], f"the exact-image job never passes {name}"
        assert str(step["env"][name]).strip(), f"{name} is wired to nothing"


def test_every_required_layer_is_recorded_by_one_machine() -> None:
    """The cross-layer level is only reachable when both records merge.

    ``validated_concurrency_level`` needs a passing row in every layer of
    ``REQUIRED_QUALIFICATION_LAYERS`` at the same level, and
    ``load_concurrency_records`` refuses to merge records whose substrate
    identity differs. The resource class in that identity is *measured* on the
    runner, so records earned on two different machines can never merge: a
    hermetic record produced by pull-request CI would leave the published index
    carrying an exact-image record that validates nothing. Both required layers
    are therefore recorded by steps of one job, on one machine, in one run.

    Derived from the layer set rather than a hard-coded pair, so adding a
    required layer without giving it a recording step fails here.
    """

    job = _workflow()["jobs"]["exact-docker"]
    recorded = {
        layer
        for layer in REQUIRED_QUALIFICATION_LAYERS
        for step in job["steps"]
        if f"--layer {layer.value}" in str(step.get("run", ""))
    }

    assert recorded == set(REQUIRED_QUALIFICATION_LAYERS)
