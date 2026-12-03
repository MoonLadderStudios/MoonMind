"""Installed dependency graph of the built test-runtime image.

The integration-ci row runs this module inside the ``test-runtime`` target of
``api_service/Dockerfile``, which extends the shared ``runtime-dependencies``
layer installed from ``poetry export`` output. Enumerating installed package
metadata here checks the dependency graph the image actually ships rather
than the runner's own environment.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
import shutil

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]

# Distributions removed with the Qdrant/RAG and native Manifest products,
# matched on PEP 503-normalized names.
_RETIRED_DISTRIBUTION = re.compile(r"^(qdrant(-client)?|llama-index(-.+)?|mem0ai)$")


def _installed_distribution_names() -> list[str]:
    names: list[str] = []
    for distribution in importlib.metadata.distributions():
        name = (distribution.metadata.get("Name") or "").strip()
        if name:
            names.append(name)
    return names


def test_installed_image_graph_carries_no_retired_distribution() -> None:
    names = _installed_distribution_names()
    assert names, "expected installed distributions to enumerate"
    normalized = (re.sub(r"[-_.]+", "-", name).lower() for name in names)
    assert [name for name in normalized if _RETIRED_DISTRIBUTION.match(name)] == []


def test_installed_image_has_no_local_agent_toolchain() -> None:
    names = {name.lower().replace("_", "-") for name in _installed_distribution_names()}
    assert names.isdisjoint({"openai", "anthropic", "google-generativeai", "gitpython"})
    assert not any(
        shutil.which(cli) for cli in ("codex", "claude", "opencode", "gemini")
    )


@pytest.mark.parametrize(
    "module_name",
    [
        "typer",
        "click",
        "fastapi",
        "temporalio",
        "httpx",
        "requests",
        "yaml",
        "sqlalchemy",
        "aiohttp",
        "boto3",
        "asyncpg",
        "psycopg2",
        "jwt",
        "watchfiles",
        "python_multipart",
    ],
)
def test_surviving_library_imports_on_installed_image_graph(module_name: str) -> None:
    assert importlib.import_module(module_name) is not None


def test_installed_image_has_no_retired_python_test_plugins() -> None:
    names = {name.lower().replace("_", "-") for name in _installed_distribution_names()}
    assert names.isdisjoint({"pytest-mock", "playwright"})
