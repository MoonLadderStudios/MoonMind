from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from tools import status_domain_audit

REPO_ROOT = Path(__file__).resolve().parents[3]
DOMAIN_FILE = "moonmind/workflows/temporal/example.py"
UNKNOWN_TOKEN_LINE = 'workflow_status_payload = {"status": "surprise_new_status"}\n'


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_status_domain_audit_reads_tracked_files_only(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, DOMAIN_FILE, UNKNOWN_TOKEN_LINE)
    _git(tmp_path, "add", DOMAIN_FILE)
    # None of these is tracked, so none of them may be read or reported.
    _write(tmp_path, "moonmind/workflows/temporal/untracked.py", UNKNOWN_TOKEN_LINE)
    _write(
        tmp_path,
        f".claude/worktrees/nested/{DOMAIN_FILE}",
        "GLOBAL_STATUS_VALUES = {'running'}\n",
    )
    (tmp_path / "moonmind/workflows/temporal/undecodable.py").write_bytes(b"\xff\xfe")

    findings = status_domain_audit.audit_repository(tmp_path)

    assert [(f.path.as_posix(), f.code, f.token) for f in findings] == [
        (DOMAIN_FILE, "unknown-status-token", "surprise_new_status")
    ]


def test_status_domain_audit_learns_its_vocabulary_from_code_not_docs(
    tmp_path: Path,
) -> None:
    # A tree with the audit and the status owners but no documentation at all.
    (tmp_path / "moonmind").mkdir()
    shutil.copy2(REPO_ROOT / "moonmind" / "__init__.py", tmp_path / "moonmind")
    shutil.copytree(
        REPO_ROOT / "moonmind" / "statuses",
        tmp_path / "moonmind" / "statuses",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (tmp_path / "tools").mkdir()
    shutil.copy2(REPO_ROOT / "tools" / "status_domain_audit.py", tmp_path / "tools")
    _git(tmp_path, "init", "-q")
    # A workflow state and a step-ledger status that only those owners define.
    _write(
        tmp_path,
        DOMAIN_FILE,
        'row = {"mm_state": "awaiting_slot", "step_status": "reviewing"}\n',
    )
    _git(tmp_path, "add", ".")
    command = [sys.executable, "-I", "tools/status_domain_audit.py"]

    clean = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)

    assert not (tmp_path / "docs").exists()
    assert clean.returncode == 0, clean.stdout + clean.stderr
    _write(tmp_path, "moonmind/workflows/temporal/new.py", UNKNOWN_TOKEN_LINE)
    _git(tmp_path, "add", ".")
    rejected = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert rejected.returncode == 1
    assert "token='surprise_new_status'" in rejected.stderr


def test_status_domain_audit_fail_on_unknown_mode_rejects_unallowlisted_token() -> None:
    allowed_tokens = status_domain_audit.approved_status_tokens()
    findings = status_domain_audit.audit_text_for_status_tokens(
        'workflow_status_payload = {"status": "surprise_new_status"}\n',
        path=Path("moonmind/workflows/temporal/example.py"),
        allowed_tokens=allowed_tokens,
        require_domain_path=False,
    )

    assert [finding.code for finding in findings] == ["unknown-status-token"]
    assert findings[0].token == "surprise_new_status"

    assert (
        status_domain_audit.audit_text_for_status_tokens(
            'payload = {"status": "running"}\n',
            path=Path("moonmind/workflows/temporal/example.py"),
            allowed_tokens=allowed_tokens,
            require_domain_path=False,
        )
        == []
    )


def test_status_domain_audit_checks_common_status_key_in_domain_files() -> None:
    findings = status_domain_audit.audit_text_for_status_tokens(
        'workflow_status_payload = {"status": "surprise_new_status"}\n',
        path=Path("moonmind/workflows/temporal/example.py"),
        allowed_tokens=status_domain_audit.approved_status_tokens(),
    )

    assert [finding.code for finding in findings] == ["unknown-status-token"]
    assert findings[0].token == "surprise_new_status"


def test_status_domain_audit_recognizes_status_comparisons_and_cases() -> None:
    findings = status_domain_audit.audit_text_for_status_tokens(
        (
            'if (workflowStatus === "surprise_new_status") {\n'
            "  return true;\n"
            "}\n"
            'case "other_surprise_status":\n'
        ),
        path=Path("moonmind/workflows/temporal/example.ts"),
        allowed_tokens=status_domain_audit.approved_status_tokens(),
    )

    assert [finding.token for finding in findings] == [
        "surprise_new_status",
        "other_surprise_status",
    ]


def test_status_domain_audit_allows_recursive_test_globs() -> None:
    findings = status_domain_audit.audit_text_for_status_tokens(
        'payload = {"status": "surprise_new_status"}\n',
        path=Path("frontend/src/components/subfolder/example.test.ts"),
        allowed_tokens=status_domain_audit.approved_status_tokens(),
    )

    assert findings == []


def test_status_domain_audit_blocks_generic_global_status_vocabulary() -> None:
    findings = status_domain_audit.audit_text_for_status_tokens(
        "GLOBAL_STATUS_VOCABULARY = {'running'}\n",
        path=Path("moonmind/workflows/temporal/example.py"),
        allowed_tokens=status_domain_audit.approved_status_tokens(),
        require_domain_path=False,
    )

    assert [finding.code for finding in findings] == [
        "generic-global-status-vocabulary"
    ]
