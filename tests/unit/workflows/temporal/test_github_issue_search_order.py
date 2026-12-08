"""Issue search starts with the oldest matching issue unless newest-first is chosen.

Exercised through the production selector, trusted loader, preset seed, and
catalog boundary, with GitHub controlled at the HTTP edge: GitHub orders the
candidates, so the request is where the choice must be visible.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from api_service.services.presets.catalog import PresetCatalogService
from moonmind.workflows.temporal import github_issue_search as search_module
from moonmind.workflows.temporal.github_issue_search import resolve_issue
from moonmind.workflows.temporal import story_output_tools
from moonmind.workflows.temporal.story_output_tools import load_github_issue_preset_brief
from tests.support.issue_claims import issue_claim_store  # noqa: F401
from tests.unit.api.test_batch_github_workflows_preset import _catalog_db
from tests.unit.workflows.temporal.test_github_issue_search_author_scope_4257 import (
    REPOSITORY,
    SELF,
    _candidate,
    _Client,
    _no_blockers,
    _Service,
)

PRESET = "github-issue-search-and-implement"
PRESET_PATH = Path(f"api_service/data/presets/{PRESET}.yaml")


@pytest.fixture
def http_plan(monkeypatch: pytest.MonkeyPatch) -> type[_Client]:
    monkeypatch.setattr(search_module.httpx, "AsyncClient", _Client)
    _Client.plan = {}
    _Client.requests = []
    return _Client


def _order_kwargs(newest_first: bool | None) -> dict[str, bool]:
    return {} if newest_first is None else {"newest_first": newest_first}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newest_first, direction, order",
    [(None, "asc", "oldest_first"), (False, "asc", "oldest_first"), (True, "desc", "newest_first")],
)
async def test_blank_search_lists_issues_in_requested_creation_order(
    http_plan: type[_Client], newest_first: bool | None, direction: str, order: str
) -> None:
    http_plan.plan = {
        "authenticated_user": {**SELF, "type": "user"},
        "list_payload": [_candidate(10, SELF)],
    }
    number, evidence = await resolve_issue(
        repository=REPOSITORY,
        query="",
        github_service=_Service(),  # type: ignore[arg-type]
        blockers_from_issue=_no_blockers,
        **_order_kwargs(newest_first),
    )
    assert number == 10
    listing = next(
        request["params"]
        for request in http_plan.requests
        if request["url"] == f"https://api.github.com/repos/{REPOSITORY}/issues"
    )
    assert listing["sort"] == "created"
    assert listing["direction"] == direction
    assert evidence["searchEvidence"]["issueOrder"] == order


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newest_first, direction, order",
    [(None, "asc", "oldest_first"), (False, "asc", "oldest_first"), (True, "desc", "newest_first")],
)
async def test_query_search_sorts_matches_in_requested_creation_order(
    http_plan: type[_Client], newest_first: bool | None, direction: str, order: str
) -> None:
    http_plan.plan = {
        "search_payload": {"incomplete_results": False, "items": [_candidate(3, SELF)]},
    }
    number, evidence = await resolve_issue(
        repository=REPOSITORY,
        query="label:bug",
        github_service=_Service(),  # type: ignore[arg-type]
        blockers_from_issue=_no_blockers,
        include_all_authors=True,
        **_order_kwargs(newest_first),
    )
    assert number == 3
    search = next(
        request["params"]
        for request in http_plan.requests
        if request["url"] == "https://api.github.com/search/issues"
    )
    assert search["sort"] == "created"
    assert search["order"] == direction
    assert evidence["searchEvidence"]["issueOrder"] == order


def test_newest_first_parsing_defaults_to_oldest_and_is_strict() -> None:
    # Omission is the documented default: plans saved before this choice
    # existed start with the oldest issue, exactly like a fresh default.
    parse = story_output_tools._parse_newest_first
    assert parse({}) is False
    assert parse({"newestFirst": False}) is False
    assert parse({"newestFirst": True}) is True
    for malformed in ("false", "true", 1, 0, None, [], {}):
        result = parse({"newestFirst": malformed})
        assert getattr(result, "status", None) == "FAILED"
        assert result.outputs["reasonCode"] == "invalid_issue_order_input"  # type: ignore[union-attr]
        assert result.outputs["field"] == "newestFirst"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_loader_rejects_stringified_order_before_searching(
    http_plan: type[_Client],
) -> None:
    result = await load_github_issue_preset_brief(
        {
            "repository": REPOSITORY,
            "issueSearch": "",
            "includeAllAuthors": False,
            "newestFirst": "true",
        },
        None,
    )
    assert result.status == "FAILED"
    assert result.outputs["reasonCode"] == "invalid_issue_order_input"
    assert http_plan.requests == []


def test_preset_seed_declares_unchecked_newest_first_choice() -> None:
    seed = yaml.safe_load(PRESET_PATH.read_text(encoding="utf-8"))
    annotations = seed["annotations"]
    prop = annotations["inputSchema"]["properties"]["newest_first"]
    assert prop["type"] == "boolean"
    assert prop["title"] == "Start with the newest issue"
    assert prop["default"] is False
    assert annotations["defaults"]["newest_first"] is False
    ui = annotations["uiSchema"]
    assert ui["newest_first"]["widget"] == "checkbox"
    assert (
        ui["include_all_authors"]["order"]
        < ui["newest_first"]["order"]
        < ui["run_verify"]["order"]
    )
    declared = next(item for item in seed["inputs"] if item["name"] == "newest_first")
    assert declared["type"] == "boolean"
    assert declared["default"] is False
    binding = seed["steps"][0]["tool"]["inputs"]
    assert binding["newestFirst"] == "{{ inputs.newest_first }}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submitted, expected",
    [({}, False), ({"newest_first": False}, False), ({"newest_first": True}, True)],
)
async def test_catalog_expansion_carries_order_choice_to_tool_binding(
    tmp_path: Path, submitted: dict[str, bool], expected: bool
) -> None:
    async with _catalog_db(tmp_path) as sessions:
        async with sessions() as session:
            catalog = PresetCatalogService(session)
            await catalog.sync_seed_templates(seed_dir=Path("api_service/data/presets"))
            expanded = await catalog.expand_template(
                slug=PRESET,
                inputs=submitted,
                context={"repository": REPOSITORY},
            )
    assert expanded["steps"][0]["tool"]["inputs"]["newestFirst"] is expected
