"""Skill name validation and local mirror source resolution."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from moonmind.config.settings import settings

logger = logging.getLogger(__name__)

class SkillResolutionError(ValueError):
    """Raised when a skill name or source cannot be resolved."""

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

def validate_skill_name(skill_name: str) -> str:
    """Validate and normalize a skill name for filesystem-safe use."""

    normalized = skill_name.strip()
    if not normalized:
        raise SkillResolutionError("Skill name cannot be blank")
    if "/" in normalized or "\\" in normalized or ".." in normalized:
        raise SkillResolutionError(
            f"Invalid skill name '{skill_name}': path separators and '..' are not allowed"
        )
    if _SKILL_NAME_RE.fullmatch(normalized) is None:
        raise SkillResolutionError(
            f"Invalid skill name '{skill_name}': only letters, digits, underscores, and dashes are allowed"
        )
    return normalized

def _file_uri(path: Path) -> str:
    return path.resolve().as_uri()

def _project_root() -> Path:
    """Resolve repository root for stable relative skill mirror paths."""

    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "pyproject.toml").is_file() or (parent / ".git").exists():
            return parent
    # Fallback for packaged environments without repository markers.
    parent_count = len(current.parents)
    if parent_count == 0:
        return Path.cwd()
    return current.parents[min(3, parent_count - 1)]

def _resolve_base_repo_path() -> Path:
    """Resolve base path used for relative skill mirror roots."""

    cfg = settings.workflow
    project_root = _project_root()
    raw_repo_root = str(cfg.repo_root or "").strip()
    if not raw_repo_root:
        return project_root

    configured = Path(raw_repo_root).expanduser()
    if configured.is_absolute():
        return configured.resolve()

    # Prefer repository-relative resolution; retain cwd fallback if explicitly used.
    repo_relative = (project_root / configured).resolve()
    cwd_relative = (Path.cwd() / configured).resolve()
    if repo_relative.exists():
        return repo_relative
    if cwd_relative.exists():
        return cwd_relative
    return repo_relative

def _resolve_mirror_root(raw_root: str | Path) -> Path:
    """Resolve configured mirror root to an absolute path."""

    candidate = Path(raw_root).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    repo_relative = (_resolve_base_repo_path() / candidate).resolve()
    if repo_relative.exists():
        return repo_relative
    cwd_relative = (Path.cwd() / candidate).resolve()
    if cwd_relative.exists():
        return cwd_relative
    return repo_relative

def resolve_skills_local_mirror_root() -> Path:
    """Resolve the configured local skills mirror root to an absolute path."""

    return _resolve_mirror_root(settings.workflow.skills_local_mirror_root)

def resolve_skill_markdown_path(skill_name: str) -> Path | None:
    """Resolve a skill's markdown file across configured local and legacy roots."""

    normalized = validate_skill_name(skill_name)
    source_uri = _resolve_local_source(normalized)
    if source_uri is None:
        return None

    parsed = urlparse(source_uri)
    if parsed.scheme != "file":
        return None

    skill_dir = Path(url2pathname(parsed.path))
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        return None
    return skill_file

def _iter_skill_mirror_roots(raw_root: str | Path) -> tuple[Path, ...]:
    """Yield effective skill roots, including nested legacy layout fallback."""

    base = _resolve_mirror_root(raw_root)
    nested = base / "skills"
    ordered: list[Path] = [base]
    if nested not in ordered:
        ordered.append(nested)
    return tuple(ordered)

def _resolve_local_source(skill_name: str) -> str | None:
    cfg = settings.workflow

    configured_roots = (
        Path(cfg.skills_local_mirror_root),
        Path(cfg.skills_legacy_mirror_root),
    )
    for configured_root in configured_roots:
        for root in _iter_skill_mirror_roots(configured_root):
            candidate = root / skill_name
            if candidate.is_dir():
                return _file_uri(candidate)
    return None

def _discover_local_skill_names() -> tuple[str, ...]:
    """Discover skill names from configured local and legacy mirrors."""

    cfg = settings.workflow
    configured_roots = (
        Path(cfg.skills_local_mirror_root),
        Path(cfg.skills_legacy_mirror_root),
    )
    discovered: list[str] = []
    seen: set[str] = set()

    for configured_root in configured_roots:
        for root in _iter_skill_mirror_roots(configured_root):
            if not root.is_dir():
                continue
            try:
                entries = sorted(root.iterdir(), key=lambda entry: entry.name)
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                if not (entry / "SKILL.md").is_file():
                    continue
                try:
                    skill_name = validate_skill_name(entry.name)
                except SkillResolutionError:
                    continue
                if skill_name in seen:
                    continue
                seen.add(skill_name)
                discovered.append(skill_name)

    return tuple(discovered)

def list_available_skill_names() -> tuple[str, ...]:
    """List currently resolvable skill names for dashboard/task selection UX."""

    cfg = settings.workflow

    # 1) Gather all raw candidate names in intended display precedence.
    raw_candidates: list[str] = []

    default_skill = str(cfg.default_skill or "").strip()
    if default_skill:
        raw_candidates.append(default_skill)

    raw_candidates.extend(_discover_local_skill_names())

    # 2) Validate and deduplicate while preserving order.
    candidates: list[str] = []
    seen: set[str] = set()
    for raw_name in raw_candidates:
        if not raw_name:
            continue
        try:
            skill_name = validate_skill_name(raw_name)
        except SkillResolutionError:
            continue

        if skill_name in seen:
            continue
        seen.add(skill_name)
        candidates.append(skill_name)

    # 3) Filter by source resolvability.
    discovered: list[str] = []
    for skill_name in candidates:
        if _resolve_local_source(skill_name) is None:
            continue
        discovered.append(skill_name)

    return tuple(discovered)
