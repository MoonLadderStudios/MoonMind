from pathlib import Path

from moonmind.services.skill_resolution import (
    _load_skill_frontmatter,
    extract_required_capabilities_from_skill_markdown,
)

_SKILL_PATH = (
    Path(__file__).resolve().parents[3]
    / ".agents"
    / "skills"
    / "code-improvement-proposal"
    / "SKILL.md"
)


def test_code_improvement_proposal_skill_frontmatter_resolves() -> None:
    assert _load_skill_frontmatter(_SKILL_PATH.parent)["name"] == (
        "code-improvement-proposal"
    )
    # Frontmatter must parse through the real resolution helper and keep the
    # default dry-run/GitHub path schedulable without Jira access.
    capabilities = extract_required_capabilities_from_skill_markdown(
        _SKILL_PATH.read_text(encoding="utf-8"),
        skill_name="code-improvement-proposal",
    )
    assert capabilities == ("git", "gh")
