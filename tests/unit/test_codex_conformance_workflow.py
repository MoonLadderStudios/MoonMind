from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "provider" / "codex" / "long_command_canary.md"


def test_codex_canary_has_dedicated_harmless_fixture() -> None:
    text = FIXTURE_PATH.read_text(encoding="utf-8")

    assert "MoonLadderStudios/MoonMind#3150" in text
    assert "var/conformance/long_command_result.json" in text
    assert "Do not mutate GitHub" in text
