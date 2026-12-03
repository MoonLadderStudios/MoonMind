"""Seeded implement presets run verification only when the operator opts in."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from api_service.services.presets.catalog import PresetCatalogService
from tests.unit.api.test_presets_service import template_db

pytestmark = [pytest.mark.asyncio]

SEED_DIR = Path(__file__).resolve().parents[3] / "api_service" / "data" / "presets"


def _slugs_offering_verification() -> list[str]:
    slugs: list[str] = []
    for path in sorted(SEED_DIR.glob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        input_names = {item.get("name") for item in document.get("inputs") or []}
        schema = (document.get("annotations") or {}).get("inputSchema") or {}
        if "run_verify" in input_names or "run_verify" in (
            schema.get("properties") or {}
        ):
            slugs.append(document["slug"])
    return slugs


def test_implement_presets_offer_verification() -> None:
    offered = set(_slugs_offering_verification())

    assert {
        "jira-implement",
        "github-issue-implement",
        "github-project-implement",
        "jira-breakdown-implement",
        "github-issue-breakdown-implement",
    } <= offered


@pytest.mark.parametrize("slug", _slugs_offering_verification())
async def test_seeded_preset_defaults_verification_off(tmp_path, slug) -> None:
    async with template_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = PresetCatalogService(session)
            await service.sync_seed_templates(seed_dir=SEED_DIR)
            template = await service.get_template(slug=slug)

    annotations = template.get("annotations") or {}
    schema_property = (
        (annotations.get("inputSchema") or {}).get("properties") or {}
    ).get("run_verify")
    if schema_property is not None:
        assert schema_property.get("default") is False
    assert (annotations.get("defaults") or {}).get("run_verify", False) is False
    declared = [item for item in template["inputs"] if item["name"] == "run_verify"]
    assert all(item["default"] is False for item in declared)


@pytest.mark.parametrize(
    ("slug", "inputs"),
    [
        (
            "jira-implement",
            {"jira_issue_key": "MM-742", "constraints": ""},
        ),
        (
            "github-issue-implement",
            {
                "github_issue": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "number": 123,
                },
                "constraints": "",
            },
        ),
    ],
)
async def test_omitted_verification_skips_the_remediation_gate(
    tmp_path, slug, inputs
) -> None:
    async with template_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = PresetCatalogService(session)
            await service.sync_seed_templates(seed_dir=SEED_DIR)
            expanded = await service.expand_template(
                slug=slug,
                inputs=inputs,
                context={"repository": "MoonLadderStudios/MoonMind"},
            )

    titles = [step["title"] for step in expanded["steps"]]
    assert "Remediation loop controller" not in titles
    assert expanded["steps"][-1]["tool"]["inputs"]["requireVerification"] is False
