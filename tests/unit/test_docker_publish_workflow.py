from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "docker-publish.yml"
DOCKERFILE_PATH = REPO_ROOT / "api_service" / "Dockerfile"


def test_application_image_packages_an_independently_executable_controller(tmp_path):
    import shlex
    import shutil
    import subprocess
    import sys

    # Materialize the relevant image-owned COPY rather than importing the
    # checkout's controller by accident. Run without application dependencies.
    for line in DOCKERFILE_PATH.read_text().splitlines():
        if not line.startswith("COPY "):
            continue
        words = shlex.split(line)
        if (
            len(words) == 3
            and words[0] == "COPY"
            and words[2].rstrip("/") == "/app/deploy/controller"
        ):
            shutil.copytree(REPO_ROOT / words[1], tmp_path / "app/deploy/controller")
    controller = tmp_path / "app/deploy/controller"
    for script in ("bootstrap.py", "server.py"):
        result = subprocess.run(
            [sys.executable, "-S", str(controller / script), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import server; assert 'active-journal-transition' in server.CONTROLLER_CAPABILITIES",
        ],
        cwd=controller,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _load_workflow() -> dict:
    assert WORKFLOW_PATH.exists(), f"Missing workflow: {WORKFLOW_PATH}"
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_app_image_ships_vendored_skills_without_moonspec_submodule() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "COPY .agents /app/.agents/" in dockerfile
    assert "moonspec" not in dockerfile


def test_release_image_build_id_is_the_published_version_tag() -> None:
    # MM-326 (4ca30b57a): Mission Control showed a build ID that differed from
    # the published tag because the merge job recomputed its own date-based
    # version. Every platform build bakes the one metadata version tag the
    # manifest is published under.
    workflow = _load_workflow()

    build = next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    build_args = build["with"].get("build-args", "")
    assert "MOONMIND_BUILD_ID=${{ needs.metadata.outputs.version_tag }}" in build_args

    merge_job = next(job for job in workflow["jobs"].values() if "image_ref" in job.get("outputs", {}))
    merge_run_steps = [step["run"] for step in merge_job["steps"] if "run" in step]
    assert any(
        "${IMAGE_NAME}:" in run and "${{ needs.metadata.outputs.version_tag }}" in run
        for run in merge_run_steps
    )
    assert all("date +" not in run and "VERSION_TAG=" not in run for run in merge_run_steps)


def test_missing_source_handoff_fails_before_artifact_download(tmp_path):
    import os
    import subprocess

    steps = _load_workflow()["jobs"]["verify-source-receipt"]["steps"]
    guard = next(
        step for step in steps
        if step.get("name") == "Require the selected source handoff before downloading"
    )
    download = next(
        step for step in steps
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert steps.index(guard) < steps.index(download)
    assert guard["env"]["SOURCE_ARTIFACT"] == download["with"]["name"]
    artifact, digest = "source-verification-123-1", "sha256:" + "a" * 64
    for handoff, accepted in [
        ({"SOURCE_ARTIFACT": "", "SOURCE_DIGEST": digest}, False),
        ({"SOURCE_ARTIFACT": artifact, "SOURCE_DIGEST": ""}, False),
        ({"SOURCE_ARTIFACT": artifact, "SOURCE_DIGEST": digest}, True),
    ]:
        result = subprocess.run(
            ["bash", "-eu", "-c", guard["run"]],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], **handoff},
            capture_output=True,
            text=True,
        )
        assert (result.returncode == 0) == accepted, result.stdout + result.stderr


def test_every_release_job_limits_its_token():
    workflow = _load_workflow()
    # Without a workflow default, an unscoped job receives the repository's
    # default GITHUB_TOKEN permissions.
    if "permissions" not in workflow:
        unscoped = [
            name for name, job in workflow["jobs"].items() if "permissions" not in job
        ]
        assert unscoped == []


def test_dockerfile_uses_buildkit_package_cache_mounts() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "RUN --mount=type=cache,target=/root/.npm" in dockerfile
    assert "RUN --mount=type=cache,target=/root/.cache/pip" in dockerfile
    assert "--mount=type=cache,target=/var/cache/apt,sharing=locked" in dockerfile
    assert "--mount=type=cache,target=/var/lib/apt/lists,sharing=locked" in dockerfile
    assert 'Binary::apt::APT::Keep-Downloaded-Packages "true";' in dockerfile


def test_runtime_project_install_precedes_non_package_asset_copies() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")

    moonmind_copy_index = dockerfile.index("COPY moonmind /app/moonmind/")
    resolver_core_copy_index = dockerfile.index(
        "COPY pr_resolver_core /app/pr_resolver_core/"
    )
    project_install_index = dockerfile.index(
        "pip install --disable-pip-version-check --no-deps ."
    )

    assert moonmind_copy_index < project_install_index
    assert resolver_core_copy_index < project_install_index
    for copied_path in (
        "COPY api_service /app/api_service/",
        "COPY .agents /app/.agents/",
    ):
        assert project_install_index < dockerfile.index(copied_path)
