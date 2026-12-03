from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
BUNDLE_DIR = REPO_ROOT / "moonspec" / "bundle"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_mm1135_specify_emits_source_acceptance_matrix() -> None:
    text = _read(SKILLS_DIR / "moonspec-specify" / "SKILL.md")

    assert "## Source Acceptance Matrix" in text
    assert "artifacts/moonspec/source-acceptance.json" in text
    assert '"schemaVersion": "v1"' in text
    assert "SRC-AC-*" in text
    assert "SRC-SURFACE-*" in text
    assert "SRC-NEG-*" in text
    assert "SRC-TEST-*" in text
    assert "repoVerifiable: false" in text
    assert "statusHint" in text


def test_mm1135_assess_skill_defines_verdicts_statuses_and_backlog() -> None:
    text = _read(SKILLS_DIR / "moonspec-assess" / "SKILL.md")
    agent = _read(SKILLS_DIR / "moonspec-assess" / "agents" / "openai.yaml")

    assert "name: moonspec-assess" in text
    assert "artifacts/moonspec/source-acceptance.json" in text
    assert "artifacts/moonspec/acceptance-assessment.json" in text
    for verdict in (
        "FULLY_IMPLEMENTED",
        "PARTIALLY_IMPLEMENTED",
        "NOT_IMPLEMENTED",
        "BLOCKED",
        "NO_DETERMINATION",
    ):
        assert verdict in text
    for status in (
        "VERIFIED",
        "PARTIAL",
        "MISSING",
        "CONFLICT",
        "UNVERIFIED",
        "OUT_OF_SCOPE",
    ):
        assert status in text
    assert "boundedBacklog" in text
    assert "Do not choose `FULLY_IMPLEMENTED`" in text
    assert "MoonSpec Assess" in agent


def test_mm1135_downstream_skills_consume_assessment_artifacts() -> None:
    expected = {
        "moonspec-plan": [
            "artifacts/moonspec/source-acceptance.json",
            "artifacts/moonspec/acceptance-assessment.json",
            "Treat `VERIFIED` source acceptance rows as regression constraints",
        ],
        "moonspec-tasks": [
            "## Source Acceptance Coverage",
        ],
        "moonspec-implement": [
            "boundedBacklog",
            "authoritative implementation backlog",
            "Do not add unrelated improvements unless they are required by a source acceptance row",
        ],
        "moonspec-verify": [
            "## Source Acceptance Matrix Verification",
        ],
    }

    for skill, snippets in expected.items():
        text = _read(SKILLS_DIR / skill / "SKILL.md")
        for snippet in snippets:
            assert snippet in text, f"Snippet '{snippet}' not found in {skill}/SKILL.md"


def test_mm1135_bundle_manifest_exports_assessment_assets() -> None:
    manifest = yaml.safe_load(_read(BUNDLE_DIR / "moonspec.bundle.yaml"))

    skill_ids = {item["id"] for item in manifest["exports"]["skills"]}
    command_ids = {item["id"] for item in manifest["exports"]["commands"]}
    doc_ids = {item["id"] for item in manifest["exports"]["docs"]}

    assert "moonspec-assess" in skill_ids
    assert "moonspec.assess" in command_ids
    assert "acceptance-assessment" in doc_ids


def test_mm1135_docs_describe_provider_neutral_protocol() -> None:
    text = _read(BUNDLE_DIR / "docs" / "MoonSpecAcceptanceAssessment.md")

    assert "artifacts/moonspec/source-acceptance.json" in text
    assert "artifacts/moonspec/acceptance-assessment.json" in text
    assert "External systems can provide a matrix" in text
    assert "Jira, GitHub, and MoonMind adapters" in text
    assert "must not become required coupling" in text
    assert "Vertical Multi-Surface Story" in text
