"""Shard selection follows what the tests import."""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from tools import select_test_suites
from tools.select_test_suites import REPO_ROOT, SuiteSelection, select_suites

# Production modules that once merged without the shards whose tests import
# them, with the shards each must select.
UNSELECTED_IMPORTERS = {
    "api_service/db/models.py": {"temporal_boundary", "reliability_journey"},
    "moonmind/config/settings.py": {
        "api_component",
        "temporal_boundary",
        "reliability_journey",
    },
    "moonmind/security/operator_admission.py": {"api_component", "temporal_boundary"},
    "moonmind/workflows/skills/approval_policy.py": {"temporal_boundary"},
    "moonmind/workflows/skills/artifact_store.py": {
        "temporal_boundary",
        "reliability_journey",
    },
    "moonmind/workflows/executions/runtime_capabilities.py": {
        "temporal_boundary",
        "reliability_journey",
    },
    "moonmind/provider_profiles/lease_client.py": {"temporal_boundary"},
}


@pytest.mark.parametrize("path", sorted(UNSELECTED_IMPORTERS))
def test_production_change_selects_every_shard_whose_tests_import_it(path):
    selection = select_suites([path], event_name="pull_request")
    assert {
        shard for shard in UNSELECTED_IMPORTERS[path] if not getattr(selection, shard)
    } == set()


def _owning_shards(test_path: str) -> set[str]:
    """Shards by directory, as tools/verify_test_shard_ownership.py owns them."""
    if test_path.startswith("tests/unit/workflows/temporal/"):
        return {"temporal_boundary"}
    if test_path.startswith(
        ("tests/unit/api/", "tests/unit/api_service/", "tests/component/api/")
    ):
        return {"api_component"}
    if test_path.startswith("tests/unit/"):
        return {"unit_fast"}
    if test_path.startswith("tests/integration/reliability/"):
        return {"reliability_journey"}
    if test_path.startswith("tests/integration/"):
        return {"integration_hermetic"}
    return set()


def _repository_module(name: str) -> str | None:
    base = REPO_ROOT.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate.relative_to(REPO_ROOT).as_posix()
    return None


@functools.cache
def _production_imports() -> tuple[tuple[str, str], ...]:
    """Return (test file, repository production module) for each direct import."""
    from tools.select_test_suites import imported_modules

    pairs = []
    for root in ("tests/unit", "tests/component/api", "tests/integration"):
        for test_file in sorted((REPO_ROOT / root).rglob("test_*.py")):
            test_path = test_file.relative_to(REPO_ROOT).as_posix()
            for name in sorted(imported_modules(test_file.read_bytes(), test_path)):
                module = _repository_module(name)
                if module is not None and not module.startswith("tests/"):
                    pairs.append((test_path, module))
    return tuple(pairs)


def _uncovered_imports(select=select_suites) -> list[str]:
    """Report each production import whose change misses its test's shard."""
    selections: dict[str, SuiteSelection] = {}
    uncovered = []
    for test_path, module in _production_imports():
        if module not in selections:
            selections[module] = select([module], event_name="pull_request")
        missing = {
            shard
            for shard in _owning_shards(test_path)
            if not getattr(selections[module], shard)
        }
        if missing:
            uncovered.append(
                f"{test_path} imports {module}, which does not select "
                f"{', '.join(sorted(missing))}"
            )
    return uncovered


def test_every_imported_production_module_selects_its_importers_shards():
    assert _uncovered_imports() == []


def test_import_coverage_check_reports_an_unselected_shard():
    uncovered = _uncovered_imports(lambda paths, **_: SuiteSelection())
    assert any(
        line.startswith("tests/unit/workflows/temporal/")
        and "moonmind/config/settings.py" in line
        and line.endswith("temporal_boundary")
        for line in uncovered
    )


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    def cache_clear():
        for cached in (
            select_test_suites._test_tree,
            select_test_suites._test_tree_importers,
            select_test_suites._slow_test_paths,
        ):
            cached.cache_clear()

    def write(files: dict[str, str]) -> Path:
        for path, text in files.items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        return tmp_path

    monkeypatch.setattr(select_test_suites, "REPO_ROOT", tmp_path)
    cache_clear()
    (tmp_path / "tools/ci").mkdir(parents=True)
    (tmp_path / "tools/ci/slow-test-paths.txt").write_text("tests/unit/test_slow.py\n")
    yield write
    cache_clear()


def test_selection_follows_support_modules_but_not_test_modules(fake_repo):
    fake_repo(
        {
            "tests/integration/reliability/test_journey.py": (
                "from tests.support.runtime import start\n"
            ),
            "tests/support/runtime.py": "from moonmind.leaf import thing\n",
            "tests/unit/test_shared.py": "import moonmind.other\n",
            "tests/unit/workflows/temporal/test_flow.py": (
                "def test_flow():\n    from tests.unit.test_shared import helper\n"
            ),
            "tests/unit/pkg/test_relative.py": "from .helpers import value\n",
            "tests/unit/pkg/helpers.py": "from moonmind import relative_target\n",
            "tests/unit/test_slow.py": (
                "import importlib\nimportlib.import_module('moonmind.slow_target')\n"
            ),
            "tests/unit/test_removed.py": "from moonmind.removed import gone\n",
        }
    )
    suites = select_test_suites.collecting_suites
    assert suites("moonmind/leaf.py") == {"reliability_journey"}
    assert suites("moonmind/other.py") == {"unit_fast"}
    assert suites("tests/unit/test_shared.py") == {"unit_fast", "temporal_boundary"}
    assert suites("moonmind/relative_target.py") == {"unit_fast"}
    assert suites("moonmind/slow_target.py") == {"unit_fast", "unit_slow"}
    # A deleted module still selects the tests that import it.
    assert suites("moonmind/removed.py") == {"unit_fast"}
    # Every import runs the parent package.
    assert suites("moonmind/__init__.py") == {
        "reliability_journey",
        "unit_fast",
        "unit_slow",
    }
    assert suites("moonmind/unimported.py") == set()


def test_conftest_and_unparsable_tests_reach_every_test_they_affect(fake_repo):
    fake_repo(
        {
            "tests/integration/conftest.py": "import moonmind.fixtures\n",
            "tests/integration/test_hermetic.py": "",
            "tests/integration/host_update/test_controller.py": "",
            "tests/integration/reliability/test_journey.py": "",
            "tests/unit/workflows/temporal/test_future.py": "match x:\n  case\n",
        }
    )
    assert select_test_suites.collecting_suites("moonmind/fixtures.py") == {
        "integration_hermetic",
        "integration_controller_journey",
        "reliability_journey",
        "temporal_boundary",
    }


def test_test_directory_data_selects_its_shard_without_an_import():
    selection = select_suites(
        ["tests/integration/reliability/compose.yaml"], event_name="pull_request"
    )
    assert selection.reliability_journey and not selection.integration_ci


@pytest.mark.parametrize(
    "paths",
    [["docs/Development/PreCommitWorkflow.md"], ["frontend/src/entrypoints/app.tsx"]],
)
def test_unrelated_changes_skip_the_import_walk(monkeypatch, paths):
    def walk():
        raise AssertionError("an unrelated change must not walk the tests")

    monkeypatch.setattr(select_test_suites, "_test_tree_importers", walk)
    selection = select_suites(paths, event_name="pull_request")
    assert not selection.unit_fast and not selection.temporal_boundary
