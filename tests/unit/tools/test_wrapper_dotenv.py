"""Test wrappers never install .env-template as a checkout's live .env.

A deployment checkout may run without .env; a wrapper that copied the template
there would hand the next ``docker compose up`` every template value. Each
wrapper runs here from a disposable checkout that has the template but no
.env, against fake Docker tools that record calls and refuse to do any work.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[3] / "tools"

# Answers the Compose capability probe, records every call, refuses the rest.
FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_DOCKER_CALLS"
[[ "$1 $2" == "compose version" ]] && exit 0
exit 97
"""


def _checkout(tmp_path: Path, wrapper: str) -> tuple[Path, dict[str, str], Path]:
    repo = tmp_path / "checkout"
    (repo / "tools").mkdir(parents=True)
    for name in (wrapper, "gnu_timeout.sh"):
        shutil.copy2(TOOLS / name, repo / "tools" / name)
    (repo / ".env-template").write_text("TEMPLATE_ONLY=1\n")
    (repo / "docker-compose.test.yaml").write_text("services: {}\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("docker", "docker-compose"):
        (binaries / name).write_text(FAKE_DOCKER)
        (binaries / name).chmod(0o755)
    (binaries / "pre-commit").write_text("#!/usr/bin/env bash\nexit 0\n")
    (binaries / "pre-commit").chmod(0o755)
    calls = tmp_path / "calls.log"
    env = {key: os.environ[key] for key in ("HOME", "LANG") if key in os.environ}
    env.update(
        PATH=str(binaries) + os.pathsep + os.environ["PATH"],
        FAKE_DOCKER_CALLS=str(calls),
        MOONMIND_TEST_COMPOSE_PROJECT_NAME="moonmind-test-dotenv-unit",
        MOONMIND_CODEX_CANARY_CANDIDATE_DIGEST="sha256:" + "0" * 64,
    )
    return repo, env, calls


def _assert_setup_done_without_dotenv(repo: Path, calls: Path, output: str) -> None:
    assert not (repo / ".env").exists(), output
    # The wrapper reached its first Compose build, so setup ran to completion.
    assert "build pytest" in calls.read_text(), output


@pytest.mark.parametrize(
    "wrapper", ["test_unit_docker.sh", "test_integration.sh", "test_codex_provider.sh"]
)
def test_bash_wrapper_setup_creates_no_dotenv(tmp_path: Path, wrapper: str) -> None:
    repo, env, calls = _checkout(tmp_path, wrapper)
    result = subprocess.run(
        ["bash", str(repo / "tools" / wrapper)],
        check=False,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    _assert_setup_done_without_dotenv(repo, calls, result.stdout + result.stderr)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is not installed")
@pytest.mark.parametrize("wrapper", ["test-integration.ps1", "test-unit.ps1"])
def test_powershell_wrapper_setup_creates_no_dotenv(
    tmp_path: Path, wrapper: str
) -> None:
    repo, env, calls = _checkout(tmp_path, wrapper)
    result = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(repo / "tools" / wrapper),
        ],
        check=False,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    _assert_setup_done_without_dotenv(repo, calls, result.stdout + result.stderr)
