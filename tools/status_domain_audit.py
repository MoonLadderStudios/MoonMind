#!/usr/bin/env python3
"""Audit MoonMind status-domain tokens in tracked source.

Keep workflow, step, and projection status literals inside the value sets that
``moonmind.statuses`` owns instead of recreating a generic global vocabulary.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parents[1]
# CI runs this file directly with a bare interpreter; the status owners import
# only the standard library.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from moonmind.statuses import (  # noqa: E402
    STEP_LEDGER_STATUS_VALUES,
    TEMPORAL_CLOSE_STATUSES,
    WORKFLOW_STATE_VALUES,
)

DOMAIN_PATH_PATTERNS = (
    "api_service/core/",
    "api_service/api/routers/executions.py",
    "api_service/db/models.py",
    "moonmind/schemas/temporal_models.py",
    "moonmind/workflows/temporal/",
    "frontend/src/utils/executionStatusPillClasses.ts",
    "frontend/src/generated/openapi.ts",
)

WORKFLOW_ROLLUP_STATUSES = frozenset(
    {
        "queued",
        "running",
        "awaiting_action",
        "waiting",
        "completed",
        "failed",
        "canceled",
    }
)
LEGACY_NO_COMMIT_TOKENS = frozenset({"no_changes"})

PROVIDER_STATUS_NORMALIZER_PATHS = (
    "moonmind/workflows/adapters/",
    "tests/unit/workflows/adapters/",
)

ALLOWED_STATUS_TOKEN_LOCATIONS = (
    {
        "domain": "historical_migration",
        "action": "allow_existing_schema_history",
        "reason": (
            "Migrations preserve historical database enum values and are not "
            "active implementation authority."
        ),
        "path_prefixes": ("api_service/migrations/",),
    },
    {
        "domain": "generated_api_fixture",
        "action": "allow_generated_contract_snapshot",
        "reason": (
            "Generated OpenAPI output mirrors backend schemas; source contracts "
            "are audited separately."
        ),
        "path_prefixes": ("frontend/src/generated/",),
    },
    {
        "domain": "provider_normalizer",
        "action": "allow_provider_raw_statuses_at_adapter_boundary",
        "reason": "Provider statuses are valid inside provider and integration normalizers.",
        "path_prefixes": PROVIDER_STATUS_NORMALIZER_PATHS,
    },
    {
        "domain": "test_fixture",
        "action": "allow_test_fixture_status_literals",
        "reason": (
            "Tests may contain raw tokens to prove normalization, rejection, "
            "and compatibility behavior."
        ),
        "path_prefixes": (
            "tests/",
            "frontend/src/**/*.test.ts",
            "frontend/src/**/*.test.tsx",
        ),
    },
)

STATUS_CONTEXT_RE = re.compile(
    r"""
    (?<![.\w])
    (?:
        (?P<keyquote>["'`])
        (?P<quoted_key>
            mm_state
            |currentTargetState
            |current_target_state
            |dashboardStatus
            |dashboard_status
            |temporalStatus
            |temporal_status
            |closeStatus
            |close_status
            |rawState
            |raw_state
            |workflowStatus
            |workflow_status
            |stepStatus
            |step_status
            |state
            |status
        )
        (?P=keyquote)
        |
        (?P<unquoted_key>
            mm_state
            |currentTargetState
            |current_target_state
            |dashboardStatus
            |dashboard_status
            |temporalStatus
            |temporal_status
            |closeStatus
            |close_status
            |rawState
            |raw_state
            |workflowStatus
            |workflow_status
            |stepStatus
            |step_status
            |state
            |status
        )
    )
    \s*(?P<operator>:|=|={2,3}|!==?|\|)\s*
    (?P<quote>["'`])(?P<token>[a-z][a-z0-9_-]*)(?P=quote)
    """,
    re.VERBOSE,
)
STATUS_CASE_RE = re.compile(
    r"""\bcase\s+(?P<quote>["'`])(?P<token>[a-z][a-z0-9_-]*)(?P=quote)""",
    re.VERBOSE,
)

STRICT_STATUS_KEYS = frozenset(
    {
        "mm_state",
        "currentTargetState",
        "current_target_state",
        "dashboardStatus",
        "dashboard_status",
        "temporalStatus",
        "temporal_status",
        "closeStatus",
        "close_status",
        "rawState",
        "raw_state",
        "workflowStatus",
        "workflow_status",
        "stepStatus",
        "step_status",
    }
)
GENERIC_STATUS_SCHEMA_FILES = frozenset(
    {
        "api_service/db/models.py",
        "moonmind/schemas/temporal_models.py",
        "frontend/src/utils/executionStatusPillClasses.ts",
        "frontend/src/generated/openapi.ts",
    }
)

GENERIC_GLOBAL_VOCABULARY_RE = re.compile(
    r"\b(?:GLOBAL|GENERIC|COMMON|UNIFIED)_STATUS(?:_VOCABULARY|_TOKENS|_VALUES|ES)?\b"
)
STATUS_DOMAIN_LINE_RE = re.compile(
    (
        r"\b(?:workflow|step|dashboard|temporal|close|raw|current_target)_status"
        r"|mm_state|currentTargetState|dashboardStatus|temporalStatus|closeStatus|rawState\b"
    ),
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AuditFinding:
    path: Path
    line_number: int
    code: str
    message: str
    token: str | None = None

    def render(self) -> str:
        location = f"{self.path.as_posix()}:{self.line_number}"
        token = f" token={self.token!r}" if self.token else ""
        return f"{location}: {self.code}: {self.message}{token}"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def approved_status_tokens() -> set[str]:
    return (
        WORKFLOW_STATE_VALUES
        | STEP_LEDGER_STATUS_VALUES
        | WORKFLOW_ROLLUP_STATUSES
        | TEMPORAL_CLOSE_STATUSES
        | LEGACY_NO_COMMIT_TOKENS
    )


def _is_domain_path(path: Path) -> bool:
    rel = path.as_posix()
    return any(
        rel == pattern.rstrip("/") or rel.startswith(pattern)
        for pattern in DOMAIN_PATH_PATTERNS
    )


def _is_allowlisted_path(path: Path) -> bool:
    rel = path.as_posix()
    for entry in ALLOWED_STATUS_TOKEN_LOCATIONS:
        for prefix in entry["path_prefixes"]:
            if "*" in prefix:
                if fnmatch.fnmatch(rel, prefix):
                    return True
            elif rel.startswith(prefix):
                return True
    return False


def _should_audit_status_match(
    *,
    path: Path,
    key: str,
    key_is_quoted: bool,
    operator: str,
    line: str,
    require_domain_path: bool,
) -> bool:
    if not require_domain_path:
        return True
    is_comparison = operator in {"==", "===", "!=", "!=="}
    if not key_is_quoted and not is_comparison:
        return False
    if key in STRICT_STATUS_KEYS:
        return True
    if path.as_posix() in GENERIC_STATUS_SCHEMA_FILES:
        if key == "status":
            return bool(STATUS_DOMAIN_LINE_RE.search(line))
        return True
    if key == "status" and _is_domain_path(path):
        return bool(STATUS_DOMAIN_LINE_RE.search(line))
    if key == "state" and is_comparison and _is_domain_path(path):
        return True
    return False


def _iter_candidate_files(root: Path) -> Iterable[Path]:
    # Only tracked source: nested checkouts, caches, deployment state and
    # submodule contents are never part of this tree's audit.
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    suffixes = {".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".yaml", ".yml"}
    for name in listed.split("\0"):
        path = Path(name)
        if path.suffix in suffixes:
            yield path


def audit_text_for_status_tokens(
    text: str,
    *,
    path: Path,
    allowed_tokens: set[str],
    require_domain_path: bool = True,
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    rel_path = path
    if _is_allowlisted_path(rel_path):
        return []
    is_domain_path = _is_domain_path(rel_path)
    for line_number, line in enumerate(text.splitlines(), start=1):
        if GENERIC_GLOBAL_VOCABULARY_RE.search(line):
            findings.append(
                AuditFinding(
                    rel_path,
                    line_number,
                    "generic-global-status-vocabulary",
                    "generic status vocabularies are forbidden; keep values domain-specific",
                )
            )
        if require_domain_path and not is_domain_path:
            continue
        for match in STATUS_CONTEXT_RE.finditer(line):
            key = match.group("quoted_key") or match.group("unquoted_key")
            if not _should_audit_status_match(
                path=rel_path,
                key=key,
                key_is_quoted=bool(match.group("quoted_key")),
                operator=match.group("operator"),
                line=line,
                require_domain_path=require_domain_path,
            ):
                continue
            token = match.group("token")
            if key == "status" and token.startswith("mm_"):
                continue
            if token not in allowed_tokens:
                findings.append(
                    AuditFinding(
                        rel_path,
                        line_number,
                        "unknown-status-token",
                        (
                            "raw status token is not in an approved workflow, "
                            "step, rollup, close, provider, fixture, or "
                            "historical domain"
                        ),
                        token,
                    )
                )
        for match in STATUS_CASE_RE.finditer(line):
            token = match.group("token")
            if token not in allowed_tokens:
                findings.append(
                    AuditFinding(
                        rel_path,
                        line_number,
                        "unknown-status-token",
                        (
                            "raw status token is not in an approved workflow, "
                            "step, rollup, close, provider, fixture, or "
                            "historical domain"
                        ),
                        token,
                    )
                )
    return findings


def audit_repository(root: Path = REPO_ROOT) -> list[AuditFinding]:
    allowed_tokens = approved_status_tokens()
    findings: list[AuditFinding] = []
    for rel in _iter_candidate_files(root):
        findings.extend(
            audit_text_for_status_tokens(
                _read_text(root / rel),
                path=rel,
                allowed_tokens=allowed_tokens,
                require_domain_path=True,
            )
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    findings = audit_repository(args.repo_root)
    if findings:
        for finding in findings:
            print(finding.render(), file=sys.stderr)
        return 1
    print("status domain audit passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
