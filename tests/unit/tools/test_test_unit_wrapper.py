"""The unit-test wrapper starts pytest without scanning the working tree first."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _copy_checkout(destination: Path) -> None:
    # The wrapper and every helper it runs live under tools/; docs/ is the rest
    # of what a checkout carries that a repository scanner would read.
    for name in ("tools", "docs"):
        shutil.copytree(
            REPO_ROOT / name,
            destination / name,
            ignore=shutil.ignore_patterns("__pycache__"),
        )


def test_python_only_run_reaches_pytest_with_a_nested_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    _copy_checkout(checkout)
    # Agent worktrees leave whole checkouts of this repository inside it.
    _copy_checkout(checkout / ".claude" / "worktrees" / "nested")

    # The wrapper prefers .venv/bin/python, so this shim lets every command
    # before pytest run on the real interpreter and stops only pytest itself.
    recorded = tmp_path / "pytest-args.txt"
    shim = checkout / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "-m" && "${2:-}" == "pytest" ]]; then\n'
        f'    printf "%s\\n" "${{@:3}}" > {shlex.quote(str(recorded))}\n'
        "    exit 0\n"
        "fi\n"
        f'exec {shlex.quote(sys.executable)} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"CI", "MOONMIND_PYTEST_JUNITXML"}
    }
    env["MOONMIND_FORCE_LOCAL_TESTS"] = "1"

    result = subprocess.run(
        ["bash", "tools/test_unit.sh", "--python-only", "tests/unit/test_example.py"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    pytest_args = recorded.read_text(encoding="utf-8").splitlines()
    assert pytest_args[-1] == "tests/unit/test_example.py"
