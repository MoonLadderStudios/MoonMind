from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "docker-publish.yml"
QUALIFICATION_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pytest-unit-tests.yml"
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


CODEX = "@openai/codex"
CLAUDE = "@anthropic-ai/claude-code"
LINUX = ("linux-x64", "linux-arm64")
CLI_BUILD_ARGS = ("CODEX_CLI_VERSION", "CLAUDE_CLI_VERSION")
# Every workflow build of the application image, as (workflow, job that
# resolves the CLI releases, job that builds the image).
APP_IMAGE_BUILDS = [
    pytest.param(WORKFLOW_PATH, "metadata", "build", id="release"),
    pytest.param(
        QUALIFICATION_WORKFLOW_PATH,
        "prepare-app-image",
        "prepare-app-image",
        id="pr-qualification-archive",
    ),
]
_EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def _npm(codex, claude, *, arm64_missing=()):
    """Registry metadata where each release ships both Linux binaries.

    A release in ``arm64_missing`` was caught mid-publish without its
    linux-arm64 binary. The last release listed carries the latest dist-tag.
    """

    def binaries(version):
        return [p for p in LINUX if not (version in arm64_missing and p == "linux-arm64")]

    docs = {
        CODEX: {"dist-tags": {"latest": codex[-1]}, "versions": {}},
        CLAUDE: {"dist-tags": {"latest": claude[-1]}, "versions": {}},
        **{f"{CLAUDE}-{p}": {"versions": {}} for p in LINUX},
    }
    for version in codex:
        # Codex publishes its binaries as npm aliases of versions of itself.
        docs[CODEX]["versions"][version] = {
            "optionalDependencies": {
                f"{CODEX}-{p}": f"npm:{CODEX}@{version}-{p}" for p in LINUX
            }
        }
        for p in binaries(version):
            docs[CODEX]["versions"][f"{version}-{p}"] = {}
    for version in claude:
        docs[CLAUDE]["versions"][version] = {
            "optionalDependencies": {f"{CLAUDE}-{p}": version for p in LINUX}
        }
        for p in binaries(version):
            docs[f"{CLAUDE}-{p}"]["versions"][version] = {}
    return docs


def _evaluate(template, context):
    """Expand ``${{ a || 'b' }}`` expressions; unknown names are empty."""

    def expand(match):
        for option in (part.strip() for part in match.group(1).split("||")):
            if option.startswith("'"):
                return option.strip("'")
            if context.get(option):
                return context[option]
        return ""

    return _EXPRESSION.sub(expand, template)


def _resolve_cli_releases(tmp_path, workflow_path, job_name, registry, variables):
    """Run the job's CLI resolution step against a fixture npm registry.

    The step runs the real resolver script; only its registry reads come from
    ``registry``. Returns the process result and the step's outputs.
    """

    job = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))["jobs"][job_name]
    step = next(
        (s for s in job["steps"] if "tools/vendor_cli_releases.py" in s.get("run", "")),
        None,
    )
    assert step, f"{workflow_path.name} job {job_name} resolves no vendor CLI releases"
    fixture = tmp_path / "npm-registry.json"
    fixture.write_text(json.dumps(registry), encoding="utf-8")
    runner = tmp_path / "fixture_registry.py"
    runner.write_text(
        "import importlib.util, json, os, sys\n"
        "args = sys.argv[1:]\n"
        "while args[0].startswith('-'):\n"
        "    args.pop(0)\n"
        "script, *argv = args\n"
        "spec = importlib.util.spec_from_file_location('vendor_cli_releases', script)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        "with open(os.environ['FIXTURE_NPM_REGISTRY'], encoding='utf-8') as docs:\n"
        "    module.fetch_packument = json.load(docs).get\n"
        "sys.exit(module.main(argv))\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("python", "python3"):
        shim = bin_dir / name
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{runner}" "$@"\n')
        shim.chmod(0o755)
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    env = {
        key: _evaluate(str(value), {f"vars.{k}": v for k, v in variables.items()})
        for key, value in (step.get("env") or {}).items()
    }
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "FIXTURE_NPM_REGISTRY": str(fixture),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
        if line
    )
    return step, result, outputs


def _app_image_cli_build_args(
    tmp_path, workflow_path, resolve_job, build_job, registry, variables=None
):
    """Return the CLI build arguments the application image build receives."""

    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    step, result, outputs = _resolve_cli_releases(
        tmp_path, workflow_path, resolve_job, registry, variables or {}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    context = {f"steps.{step['id']}.outputs.{k}": v for k, v in outputs.items()}
    if build_job != resolve_job:
        context.update(
            {
                f"needs.{resolve_job}.outputs.{name}": _evaluate(value, context)
                for name, value in workflow["jobs"][resolve_job]["outputs"].items()
            }
        )
    build = next(
        step
        for step in workflow["jobs"][build_job]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
        and step["with"].get("target") == "api-runtime"
    )
    build_args = dict(
        line.split("=", 1)
        for line in _evaluate(build["with"]["build-args"], context).splitlines()
        if line.strip()
    )
    return {name: build_args.get(name) for name in CLI_BUILD_ARGS}


@pytest.mark.parametrize(("workflow_path", "resolve_job", "build_job"), APP_IMAGE_BUILDS)
def test_app_image_build_receives_the_newest_fully_published_cli_releases(
    tmp_path, workflow_path, resolve_job, build_job
):
    # #5511: with a constant managed-tooling RUN instruction, the type=gha
    # layer cache kept serving old CLIs until the Node base image changed.
    # Each build now receives the releases resolved for it, so a new vendor
    # release changes the layer's inputs.
    before = _npm(codex=["0.172.0"], claude=["2.1.336"])
    assert _app_image_cli_build_args(
        tmp_path, workflow_path, resolve_job, build_job, before
    ) == {"CODEX_CLI_VERSION": "0.172.0", "CLAUDE_CLI_VERSION": "2.1.336"}

    # Claude Code 2.1.341 is still missing its linux-arm64 binary, so the
    # newest release published for both architectures is 2.1.340.
    after = _npm(
        codex=["0.172.0", "0.173.0"],
        claude=["2.1.336", "2.1.340", "2.1.341"],
        arm64_missing={"2.1.341"},
    )
    assert _app_image_cli_build_args(
        tmp_path, workflow_path, resolve_job, build_job, after
    ) == {"CODEX_CLI_VERSION": "0.173.0", "CLAUDE_CLI_VERSION": "2.1.340"}


@pytest.mark.parametrize(("workflow_path", "resolve_job", "build_job"), APP_IMAGE_BUILDS)
def test_hold_variables_keep_the_app_image_on_one_cli_release(
    tmp_path, workflow_path, resolve_job, build_job
):
    # The shared host image's hold variables also hold the application image.
    registry = _npm(codex=["0.170.0", "0.173.0"], claude=["2.1.330", "2.1.336"])
    held = {"CODEX_CLI_VERSION_HOLD": "0.170.0", "CLAUDE_CLI_VERSION_HOLD": "2.1.330"}
    assert _app_image_cli_build_args(
        tmp_path, workflow_path, resolve_job, build_job, registry, held
    ) == {"CODEX_CLI_VERSION": "0.170.0", "CLAUDE_CLI_VERSION": "2.1.330"}

    cleared = {"CODEX_CLI_VERSION_HOLD": "", "CLAUDE_CLI_VERSION_HOLD": "2.1.330"}
    assert _app_image_cli_build_args(
        tmp_path, workflow_path, resolve_job, build_job, registry, cleared
    ) == {"CODEX_CLI_VERSION": "0.173.0", "CLAUDE_CLI_VERSION": "2.1.330"}


@pytest.mark.parametrize(
    "hold",
    ["2.1.279", "2.1.336\nCODEX_CLI_VERSION=0.1.0"],
    ids=["below-floor", "not-a-release"],
)
def test_unusable_hold_stops_the_release_before_the_image_builds(tmp_path, hold):
    # A failed resolution keeps the published image: the platform builds
    # need the metadata job, and nothing reaches the build arguments.
    workflow = _load_workflow()
    assert "metadata" in workflow["jobs"]["build"]["needs"]
    registry = _npm(codex=["0.173.0"], claude=["2.1.336"])
    _, result, outputs = _resolve_cli_releases(
        tmp_path, WORKFLOW_PATH, "metadata", registry, {"CLAUDE_CLI_VERSION_HOLD": hold}
    )
    assert result.returncode != 0
    assert outputs == {}


def test_local_app_image_builds_default_to_the_latest_cli_releases():
    # Compose and local builds pass no CLI arguments. The workflow build
    # arguments must name the ARGs the managed-tooling stage reads.
    stage = DOCKERFILE_PATH.read_text(encoding="utf-8").split(
        "AS managed-tooling\n", 1
    )[1].split("\nFROM ", 1)[0]
    defaults = dict(re.findall(r"^ARG (\w+)=(\S+)$", stage, re.MULTILINE))
    assert {name: defaults.get(name) for name in CLI_BUILD_ARGS} == {
        name: "latest" for name in CLI_BUILD_ARGS
    }
