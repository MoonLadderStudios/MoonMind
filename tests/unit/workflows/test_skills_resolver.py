"""Unit tests for skill name validation and local mirror resolution."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from moonmind.workflows.skills.resolver import (
    SkillResolutionError,
    list_available_skill_names,
    resolve_skill_markdown_path,
    validate_skill_name,
)

@pytest.fixture
def skills_mirror(tmp_path, monkeypatch):
    mirror = tmp_path / "skills"
    legacy = tmp_path / "legacy"
    mirror.mkdir(parents=True)
    legacy.mkdir(parents=True)

    for root, name in ((mirror, "auto"), (mirror, "docs-lint"), (legacy, "legacy")):
        skill_dir = root / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: test\n---\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_local_mirror_root",
        str(mirror),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_legacy_mirror_root",
        str(legacy),
        raising=False,
    )
    return mirror, legacy

@pytest.mark.parametrize("skill_name", ["../evil", "a/b", "a\\b", "..", "bad name"])
def test_validate_skill_name_rejects_unsafe_names(skill_name):
    with pytest.raises(SkillResolutionError, match="Invalid skill name"):
        validate_skill_name(skill_name)

def test_resolve_skill_markdown_path_resolves_jira_issue_updater_repo_skill(
    monkeypatch,
):
    repo_root = Path(__file__).resolve().parents[3]
    active_skill = repo_root / ".agents" / "skills" / "jira-issue-updater"
    retired_skill = repo_root / ".agents" / "skills" / ("jira-" + "task-update")

    assert (active_skill / "SKILL.md").is_file()
    assert not retired_skill.exists()

    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.repo_root",
        str(repo_root),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_local_mirror_root",
        ".agents/skills/local",
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_legacy_mirror_root",
        ".agents/skills",
        raising=False,
    )

    assert resolve_skill_markdown_path("jira-issue-updater") == (
        active_skill / "SKILL.md"
    ).resolve()

def test_list_available_skill_names_discovers_local_roots(
    skills_mirror, monkeypatch
):
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.default_skill",
        "auto",
        raising=False,
    )

    assert list_available_skill_names() == ("auto", "docs-lint", "legacy")

def test_list_available_skill_names_default_skill_without_local_mirror(
    monkeypatch, tmp_path
):
    """A default_skill without a local mirror is not listed."""
    empty_root = tmp_path / "empty"
    empty_root.mkdir(parents=True)

    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_local_mirror_root",
        str(empty_root),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_legacy_mirror_root",
        str(empty_root),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.default_skill",
        "auto",
        raising=False,
    )

    # With no local mirror, the default_skill has no on-disk path, so
    # list_available_skill_names returns an empty tuple.
    assert list_available_skill_names() == ()

def test_list_available_skill_names_resolves_relative_roots_from_repo_root(
    monkeypatch, tmp_path
):
    repo_root = tmp_path / "repo"
    local_root = repo_root / ".agents" / "skills" / "local"
    legacy_root = repo_root / ".agents" / "skills"
    legacy_nested_root = legacy_root / "skills"
    local_root.mkdir(parents=True)
    legacy_nested_root.mkdir(parents=True)

    local_skill = local_root / "local-tool"
    local_skill.mkdir()
    (local_skill / "SKILL.md").write_text("name: local-tool\n", encoding="utf-8")

    legacy_skill = legacy_nested_root / "speckit-orchestrate"
    legacy_skill.mkdir()
    (legacy_skill / "SKILL.md").write_text(
        "name: speckit-orchestrate\n", encoding="utf-8"
    )

    outside_cwd = tmp_path / "elsewhere"
    outside_cwd.mkdir()
    monkeypatch.chdir(outside_cwd)

    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.repo_root",
        str(repo_root),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_local_mirror_root",
        ".agents/skills/local",
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_legacy_mirror_root",
        ".agents/skills",
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.default_skill",
        "auto",
        raising=False,
    )

    assert list_available_skill_names() == (
        "local-tool",
        "speckit-orchestrate",
    )

def test_list_available_skill_names_falls_back_to_cwd_when_repo_root_mirror_missing(
    monkeypatch, tmp_path
):
    repo_root = tmp_path / "repo-without-skills"
    repo_root.mkdir(parents=True)

    cwd_root = tmp_path / "workspace"
    local_root = cwd_root / ".agents" / "skills" / "local"
    local_root.mkdir(parents=True)
    local_skill = local_root / "local-gate-tool"
    local_skill.mkdir()
    (local_skill / "SKILL.md").write_text("name: local-gate-tool\n", encoding="utf-8")

    monkeypatch.chdir(cwd_root)

    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.repo_root",
        str(repo_root),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_local_mirror_root",
        ".agents/skills/local",
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.skills_legacy_mirror_root",
        ".agents/skills",
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.resolver.settings.workflow.default_skill",
        "auto",
        raising=False,
    )

    assert list_available_skill_names() == ("local-gate-tool",)

def test_project_root_fallback_handles_shallow_paths(monkeypatch):
    resolver_module = sys.modules[SkillResolutionError.__module__]
    monkeypatch.setattr(resolver_module, "__file__", "/x.py", raising=False)

    assert resolver_module._project_root() == Path("/")
