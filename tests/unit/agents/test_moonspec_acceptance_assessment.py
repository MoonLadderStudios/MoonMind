from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
BUNDLE_DIR = REPO_ROOT / "moonspec" / "bundle"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_mm1135_bundle_manifest_exports_assessment_assets() -> None:
    manifest = yaml.safe_load(_read(BUNDLE_DIR / "moonspec.bundle.yaml"))

    skill_ids = {item["id"] for item in manifest["exports"]["skills"]}
    command_ids = {item["id"] for item in manifest["exports"]["commands"]}
    doc_ids = {item["id"] for item in manifest["exports"]["docs"]}

    assert "moonspec-assess" in skill_ids
    assert "moonspec.assess" in command_ids
    assert "acceptance-assessment" in doc_ids
