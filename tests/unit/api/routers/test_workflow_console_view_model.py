"""Unit tests for workflow console view-model helpers."""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import patch

import pytest

import api_service.api.routers.workflow_console_view_model as dashboard_view_model
from api_service.services.settings_catalog import (
    EffectiveSettingValue,
    SettingDiagnostic,
)
from moonmind.config.settings import (
    FeatureFlagsSettings,
    TemporalDashboardSettings,
    settings,
)

def test_normalize_status_maps_temporal_awaiting_external_to_action() -> None:
    assert (
        dashboard_view_model.normalize_status("temporal", "awaiting_external")
        == "awaiting_action"
    )

def test_normalize_status_maps_temporal_executing_to_running() -> None:
    assert dashboard_view_model.normalize_status("temporal", "executing") == "running"

def test_normalize_status_maps_temporal_planning_to_running() -> None:
    assert dashboard_view_model.normalize_status("temporal", "planning") == "running"

def test_normalize_status_maps_temporal_canceled_spellings_to_canceled() -> None:
    assert dashboard_view_model.normalize_status("temporal", "canceled") == "canceled"
    assert dashboard_view_model.normalize_status("temporal", "cancelled") == "canceled"

def test_normalize_status_fallback_for_unknown_source() -> None:
    assert dashboard_view_model.normalize_status("unknown-source", "anything") == "queued"

def test_status_maps_returns_copy() -> None:
    mapping = dashboard_view_model.status_maps()
    mapping["temporal"]["queued"] = "changed"
    assert dashboard_view_model.status_maps()["temporal"]["queued"] == "queued"

def test_build_runtime_config_contains_expected_keys(monkeypatch) -> None:
    monkeypatch.setattr(settings.anthropic, "anthropic_api_key", None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", False
    )

    config = dashboard_view_model.build_runtime_config("/workflows")
    assert "retrievalAuthoring" not in config["system"]
    assert config["initialPath"] == "/workflows"
    assert config["pollIntervalsMs"]["list"] > 0
    assert config["sources"]["temporal"]["list"] == "/api/executions"
    assert config["sources"]["temporal"]["create"] == "/api/executions"
    assert config["sources"]["temporal"]["detail"] == "/api/executions/{workflowId}"
    assert config["sources"]["temporal"]["steps"] == "/api/executions/{workflowId}/steps"
    assert (
        config["sources"]["temporal"]["update"] == "/api/executions/{workflowId}/update"
    )
    # MoonLadderStudios/MoonMind#4187: the native Manifest product is retired
    # and its manifest-status/manifest-nodes routes are removed
    # (test_retired_manifest_status_route_is_gone,
    # test_retired_manifest_nodes_route_is_gone). The served boot payload
    # must not advertise links to removed routes; historical
    # manifest_ref/manifestArtifactRef reads stay served through the
    # execution list/detail projections, not through retired endpoints.
    assert "manifestStatus" not in config["sources"]["temporal"]
    assert "manifestNodes" not in config["sources"]["temporal"]
    assert (
        config["sources"]["temporal"]["signal"] == "/api/executions/{workflowId}/signal"
    )
    assert (
        config["sources"]["temporal"]["cancel"] == "/api/executions/{workflowId}/cancel"
    )
    assert (
        config["sources"]["temporal"]["artifacts"]
        == "/api/executions/{namespace}/{workflowId}/{temporalRunId}/artifacts"
    )
    assert config["sources"]["temporal"]["artifactCreate"] == "/api/artifacts"
    assert (
        config["sources"]["temporal"]["artifactMetadata"]
        == "/api/artifacts/{artifactId}"
    )
    assert (
        config["sources"]["temporal"]["artifactPresignDownload"]
        == "/api/artifacts/{artifactId}/presign-download"
    )
    assert (
        config["sources"]["temporal"]["artifactDownload"]
        == "/api/artifacts/{artifactId}/download"
    )
    assert config["sources"]["github"]["branches"] == (
        "/api/github/branches?repository={repository}"
    )
    assert config["sources"]["agentRuns"]["observabilitySummary"] == "/api/agent-runs/{agentRunId}/observability-summary"
    assert config["sources"]["agentRuns"]["observabilityEvents"] == "/api/agent-runs/{agentRunId}/observability/events"
    assert config["sources"]["agentRuns"]["logsStream"] == "/api/agent-runs/{agentRunId}/logs/stream"
    assert config["sources"]["agentRuns"]["logsStdout"] == "/api/agent-runs/{agentRunId}/logs/stdout"
    assert config["sources"]["agentRuns"]["logsStderr"] == "/api/agent-runs/{agentRunId}/logs/stderr"
    assert config["sources"]["agentRuns"]["logsMerged"] == "/api/agent-runs/{agentRunId}/logs/merged"
    assert config["sources"]["agentRuns"]["diagnostics"] == "/api/agent-runs/{agentRunId}/diagnostics"
    assert config["sources"]["agentRuns"]["artifactSession"] == "/api/agent-runs/{agentRunId}/artifact-sessions/{sessionId}"
    assert config["sources"]["agentRuns"]["artifactSessionControl"] == "/api/agent-runs/{agentRunId}/artifact-sessions/{sessionId}/control"
    assert config["sources"]["agentRuns"]["sessionResources"] == "/api/sessions/{sessionId}/resources"
    assert "proposals" not in config["sources"]
    assert "speckit" not in config["sources"]
    assert "orchestrator" not in config["sources"]
    assert "externalRuns" not in config["sources"]
    assert "jira" not in config["sources"]
    assert "jiraIntegration" not in config["system"]
    assert "external" not in config["statusMaps"]
    temporal_dashboard = config["features"]["temporalDashboard"]
    assert not {"enabled", "listEnabled", "detailEnabled"} & temporal_dashboard.keys()
    assert temporal_dashboard["actionsEnabled"] is True
    assert temporal_dashboard["submitEnabled"] is True
    assert temporal_dashboard["temporalWorkflowEditing"] is False
    assert temporal_dashboard["debugFieldsEnabled"] is False
    assert config["statusMaps"]["temporal"]["executing"] == "running"
    assert "defaultRepository" in config["system"]
    omnigent_catalog = config["system"]["omnigentExecutionCatalog"]
    assert omnigent_catalog["profiles"][0]["ref"] == "omnigent-codex@1"
    assert {policy["hostMode"] for policy in omnigent_catalog["policies"]} == {
        "on_demand_docker",
    }
    assert "buildId" in config["system"]
    assert config["system"]["defaultRuntime"] == "omnigent"
    assert "defaultModel" in config["system"]
    assert "defaultEffort" in config["system"]
    assert "defaultModelByRuntime" in config["system"]
    assert "defaultEffortByRuntime" in config["system"]
    assert "workerRuntimeEnv" not in config["system"]
    assert config["system"]["supportedRuntimes"] == [
        "omnigent",
        "codex_cli",
        "claude_code",
    ]
    assert "runtimeCommandPreview" in config["system"]
    assert "claude_code" in config["system"]["supportedWorkerRuntimes"]
    assert "presetCatalog" in config["system"]
    assert "enabled" in config["system"]["presetCatalog"]
    assert "templateSaveEnabled" in config["system"]["presetCatalog"]
    assert config["system"]["presetCatalog"]["list"] == "/api/presets"
    assert config["system"]["presetCatalog"]["detail"] == "/api/presets/{slug}"
    assert config["system"]["presetCatalog"]["expand"] == "/api/presets/{slug}:expand"
    attachment_policy = config["system"]["attachmentPolicy"]
    assert attachment_policy["enabled"] is True
    assert attachment_policy["maxCount"] >= 1
    assert attachment_policy["maxBytes"] >= 1
    assert attachment_policy["totalBytes"] >= attachment_policy["maxBytes"]
    assert "image/png" in attachment_policy["allowedContentTypes"]


def test_build_runtime_config_exposes_browser_safe_runtime_command_preview_metadata() -> None:
    config = dashboard_view_model.build_runtime_config("/workflows/new")

    preview = config["system"]["runtimeCommandPreview"]
    assert preview["hintCatalogVersion"] == "2026-05-13"
    assert preview["runtimes"]["codex_cli"] == {
        "slashCommandPassthrough": True,
        "renderMode": "prompt_prefix",
        "commandHintsRef": "codex_cli",
    }
    assert preview["runtimes"]["claude_code"] == {
        "slashCommandPassthrough": True,
        "renderMode": "prompt_prefix",
        "commandHintsRef": "claude_code",
    }
    assert "codex_cloud" not in preview["runtimes"]
    assert "review" in preview["knownRuntimeCommandHints"]
    assert preview["knownRuntimeCommandHints"]["review"]["aliases"] == ["/review"]
    serialized = repr(preview).lower()
    assert "token" not in serialized
    assert "password" not in serialized
    assert "secret" not in serialized

def test_build_runtime_config_never_exposes_jira_browser(monkeypatch) -> None:
    # The Jira connector stays available to workflows, and a stale retired
    # Create-page browser flag left in an operator's environment must not
    # bring back browser endpoints or UI config.
    monkeypatch.setenv("JIRA_CREATE_PAGE_ENABLED", "true")
    monkeypatch.setattr(settings, "feature_flags", FeatureFlagsSettings(_env_file=None))
    monkeypatch.setattr(settings.atlassian.jira, "jira_enabled", True)
    monkeypatch.setattr(settings.atlassian.jira, "jira_tool_enabled", True)

    config = dashboard_view_model.build_runtime_config("/workflows/new")

    assert "jira" not in config["sources"]
    assert "jiraIntegration" not in config["system"]

def test_build_runtime_config_includes_dashboard_build_metadata(monkeypatch) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_ID", "20260408.1703")

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["buildId"] == "20260408.1703"

def test_build_runtime_config_reads_baked_build_id_when_env_missing(
    monkeypatch,
    tmp_path,
) -> None:
    build_id_path = tmp_path / ".moonmind-build-id"
    build_id_path.write_text("20260408.1703\n", encoding="utf-8")
    monkeypatch.delenv("MOONMIND_BUILD_ID", raising=False)
    monkeypatch.setenv("MOONMIND_BUILD_ID_PATH", str(build_id_path))

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["buildId"] == "20260408.1703"

def test_build_runtime_config_normalizes_attachment_policy_settings(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_max_count", 0)
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_max_bytes", 0)
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_total_bytes", 0)
    monkeypatch.setattr(
        settings.workflow,
        "agent_job_attachment_allowed_content_types",
        (),
    )

    config = dashboard_view_model.build_runtime_config("/workflows")
    attachment_policy = config["system"]["attachmentPolicy"]

    assert isinstance(attachment_policy["enabled"], bool)
    assert attachment_policy["maxCount"] == 1
    assert attachment_policy["maxBytes"] == 1
    assert attachment_policy["totalBytes"] == 1
    assert attachment_policy["allowedContentTypes"] == [
        "image/png",
        "image/jpeg",
        "image/webp",
        "text/plain",
        "text/markdown",
    ]

def test_build_runtime_config_default_matches_omitted_submission(monkeypatch) -> None:
    """The form preselects what an omitted CLI/API runtime would select.

    A worker process's runtime env is not an authoring default: the form
    submits its displayed runtime as authored, so a different preselection
    would send the same request to a different Backend by caller.
    """

    from moonmind.workflows.executions.runtime_target_selection import (
        AuthoringSurface,
        resolve_runtime_target_selection,
    )

    monkeypatch.setenv("MOONMIND_WORKER_RUNTIME", "claude_code")
    monkeypatch.setenv("MOONMIND_CLAUDE_MODEL", "claude-test-model")
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert config["system"]["defaultRuntime"] == resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=settings.workflow,
        record_metrics=False,
    ).runtime_id
    assert config["system"]["defaultRuntime"] == "omnigent"
    assert config["system"]["defaultModelByRuntime"]["claude_code"] == (
        "claude-test-model"
    )

def test_build_runtime_config_uses_claude_from_runtime_override(monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_API_KEY", "enabled")

    config = dashboard_view_model.build_runtime_config(
        "/workflows", default_runtime_override="claude_code"
    )

    assert config["system"]["supportedRuntimes"] == [
        "omnigent",
        "codex_cli",
        "claude_code",
    ]
    assert config["system"]["defaultRuntime"] == "claude_code"
    assert config["system"]["defaultModel"] == "claude-opus-4-8"

def test_build_runtime_config_uses_settings_defaults(monkeypatch) -> None:
    monkeypatch.setattr(settings.workflow, "github_repository", "Octo/Repo")
    monkeypatch.setattr(settings.github, "github_repos", None)
    monkeypatch.setattr(settings.github, "github_token", None)
    monkeypatch.setattr(settings.workflow, "codex_model", "gpt-test-codex")
    monkeypatch.setattr(settings.workflow, "codex_effort", "medium")
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    monkeypatch.setenv("MOONMIND_CLAUDE_MODEL", "claude-test-model")
    monkeypatch.setattr(settings.workflow, "default_publish_mode", "branch")

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["defaultRepository"] == "Octo/Repo"
    assert config["system"]["repositoryOptions"] == {
        "items": [{"value": "Octo/Repo", "label": "Octo/Repo", "source": "default"}],
        "error": None,
    }
    assert config["system"]["defaultModel"] == "gpt-test-codex"
    assert config["system"]["defaultEffort"] == "medium"
    assert config["system"]["defaultModelByRuntime"]["codex_cli"] == "gpt-test-codex"
    assert config["system"]["defaultModelByRuntime"]["claude_code"] == "claude-test-model"
    assert config["system"]["defaultEffortByRuntime"]["codex_cli"] == "medium"
    assert config["system"]["defaultPublishMode"] == "branch"

def test_build_runtime_config_includes_configured_repository_options(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "github_repository", "Octo/Repo")
    monkeypatch.setattr(
        settings.github,
        "github_repos",
        "Octo/Repo, MoonLadderStudios/MoonMind, https://github.com/Example/App.git, bad-value",
    )
    monkeypatch.setattr(settings.github, "github_token", None)

    config = dashboard_view_model.build_runtime_config("/workflows/new")

    assert config["system"]["repositoryOptions"]["items"] == [
        {"value": "Octo/Repo", "label": "Octo/Repo", "source": "default"},
        {
            "value": "MoonLadderStudios/MoonMind",
            "label": "MoonLadderStudios/MoonMind",
            "source": "configured",
        },
        {"value": "Example/App", "label": "Example/App", "source": "configured"},
    ]

def test_build_runtime_config_includes_credential_visible_github_repositories(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "github_repository", "Octo/Repo")
    monkeypatch.setattr(settings.github, "github_repos", None)
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_fetch_github_repository_options",
        lambda token: (
            [
                dashboard_view_model.RepositoryOption(
                    value="MoonLadderStudios/MoonMind",
                    label="MoonLadderStudios/MoonMind",
                    source="github",
                )
            ],
            None,
        ),
    )

    config = dashboard_view_model.build_runtime_config("/workflows/new")

    assert config["system"]["repositoryOptions"]["items"] == [
        {"value": "Octo/Repo", "label": "Octo/Repo", "source": "default"},
        {
            "value": "MoonLadderStudios/MoonMind",
            "label": "MoonLadderStudios/MoonMind",
            "source": "github",
        },
    ]

def test_build_runtime_config_sanitizes_repository_options_and_errors(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        settings.workflow,
        "github_repository",
        "https://token@example.com/Secret/Repo.git",
    )
    monkeypatch.setattr(
        settings.github,
        "github_repos",
        "Octo/Repo, octo/repo, https://github.com/Valid/Repo.git?token=secret, git@github.com:Another/Repo.git",
    )
    monkeypatch.setattr(settings.github, "github_token", "ghp_secret_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_fetch_github_repository_options",
        lambda token: (
            [],
            "GitHub repository discovery failed; ghp_secret_token was not exposed.",
        ),
    )

    config = dashboard_view_model.build_runtime_config("/workflows/new")

    assert config["system"]["repositoryOptions"]["items"] == [
        {"value": "Octo/Repo", "label": "Octo/Repo", "source": "configured"},
        {"value": "Another/Repo", "label": "Another/Repo", "source": "configured"},
    ]
    assert "ghp_secret_token" not in config["system"]["repositoryOptions"]["error"]

def test_build_runtime_config_carries_discovered_default_branches(
    monkeypatch,
) -> None:
    """Discovery already returns each repository's default branch, so the
    Create page can show it without waiting on a second GitHub lookup."""

    monkeypatch.setattr(settings.workflow, "github_repository", "Octo/Repo")
    monkeypatch.setattr(settings.github, "github_repos", "Example/App")
    monkeypatch.setattr(settings.github, "github_token", "ghp_default_branch_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model, "_GITHUB_REPOSITORY_OPTIONS_CACHE", {}
    )

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return [
                {"full_name": "octo/repo", "default_branch": "trunk"},
                {
                    "full_name": "MoonLadderStudios/MoonMind",
                    "default_branch": "main",
                },
            ]

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    config = dashboard_view_model.build_runtime_config("/workflows/new")

    assert config["system"]["repositoryOptions"]["items"] == [
        {
            "value": "Octo/Repo",
            "label": "Octo/Repo",
            "source": "default",
            "defaultBranch": "trunk",
        },
        {"value": "Example/App", "label": "Example/App", "source": "configured"},
        {
            "value": "MoonLadderStudios/MoonMind",
            "label": "MoonLadderStudios/MoonMind",
            "source": "github",
            "defaultBranch": "main",
        },
    ]

def test_build_repository_branch_options_uses_github_lookup(monkeypatch) -> None:
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_github_branch_options",
        lambda token, repository, query="", limit=20: (
            [
                dashboard_view_model.BranchOption(
                    value="main",
                    label="main",
                    source="github",
                ),
                dashboard_view_model.BranchOption(
                    value="feature/create-page",
                    label="feature/create-page",
                    source="github",
                ),
            ],
            None,
            None,
            False,
        ),
    )
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_repository_default_branch",
        lambda token, repository: ("main", None),
    )

    payload = dashboard_view_model.build_repository_branch_options("Octo/Repo")

    assert payload == {
        "items": [
            {"value": "main", "label": "main", "source": "github"},
            {
                "value": "feature/create-page",
                "label": "feature/create-page",
                "source": "github",
            },
        ],
        "error": None,
        "defaultBranch": "main",
        "hasMore": False,
    }


def test_build_repository_branch_options_reports_has_more(monkeypatch) -> None:
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_github_branch_options",
        lambda token, repository, query="", limit=20: (
            [
                dashboard_view_model.BranchOption(
                    value="main",
                    label="main",
                    source="github",
                ),
            ],
            None,
            None,
            True,
        ),
    )
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_repository_default_branch",
        lambda token, repository: ("main", None),
    )

    payload = dashboard_view_model.build_repository_branch_options("Octo/Repo")

    assert payload["hasMore"] is True
    assert payload["defaultBranch"] == "main"


def test_fetch_github_branch_options_reads_single_bounded_page(monkeypatch) -> None:
    branch_payload = {
        "json": [{"name": "main"}, {"name": "feature/page-one"}],
        "links": {"next": {"url": "https://api.github.com/page/2"}},
    }
    calls = []

    class FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload
            self.links = payload["links"]

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return self._payload["json"]

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            calls.append({"url": url, "headers": headers, "params": params})
            return FakeResponse(branch_payload)

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    options, error, default_branch, has_more = (
        dashboard_view_model._fetch_github_branch_options(
            "ghp_test_token",
            "Octo/Repo",
        )
    )

    assert error is None
    # Suggestion search never fetches metadata: one bounded branch page only.
    assert default_branch is None
    # Bounded cold discovery: only one page is read; the advertised next page
    # is reported via has_more instead of being drained automatically.
    assert [option.value for option in options] == [
        "main",
        "feature/page-one",
    ]
    assert has_more is True
    assert calls == [
        {
            "url": "https://api.github.com/repos/Octo/Repo/branches",
            "headers": {
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer ghp_test_token",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            "params": {"per_page": 20},
        },
    ]


def test_fetch_github_branch_options_filters_single_page_locally(
    monkeypatch,
) -> None:
    class FakeResponse:
        def __init__(self, payload: object, links: object = None) -> None:
            self._payload = payload
            self.links = links or {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            assert url == "https://api.github.com/repos/Octo/Repo/branches"
            return FakeResponse(
                [{"name": "main"}, {"name": "Feature/Page-One"}],
                links={},
            )

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    options, error, default_branch, has_more = (
        dashboard_view_model._fetch_github_branch_options(
            "ghp_test_token", "Octo/Repo", query="feat"
        )
    )

    assert error is None
    assert [option.value for option in options] == ["Feature/Page-One"]
    assert default_branch is None
    assert has_more is False


def test_fetch_github_branch_options_reports_page_failure_without_metadata(
    monkeypatch,
) -> None:
    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = payload
            self.links = {}

        def raise_for_status(self) -> None:
            raise dashboard_view_model.httpx.HTTPError("branch page failed")

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            assert url == "https://api.github.com/repos/Octo/Repo/branches"
            return FakeResponse([])

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    options, error, default_branch, has_more = (
        dashboard_view_model._fetch_github_branch_options(
            "ghp_test_token", "Octo/Repo"
        )
    )

    assert options == []
    assert error == "GitHub branch lookup is unavailable."
    assert default_branch is None
    assert has_more is False

def test_fetch_github_branch_options_fetches_only_branch_page(
    monkeypatch,
) -> None:
    calls = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = payload
            self.links = {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            calls.append({"url": url, "params": params})
            return FakeResponse([{"name": "main"}, {"name": "feature/page-one"}])

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    options, error, default_branch, _has_more = (
        dashboard_view_model._fetch_github_branch_options(
            "ghp_test_token",
            "Octo/Repo",
        )
    )

    assert error is None
    assert default_branch is None
    assert [option.value for option in options] == ["main", "feature/page-one"]
    # Suggestion search is metadata-free: exactly one branch-page request.
    assert calls == [
        {
            "url": "https://api.github.com/repos/Octo/Repo/branches",
            "params": {"per_page": 20},
        },
    ]

def test_fetch_github_branch_exact_matches_case_sensitively(
    monkeypatch,
) -> None:
    seen_urls = []

    class FakeResponse:
        def __init__(self, payload: object, status: int = 200) -> None:
            self._payload = payload
            self.status_code = status
            self.links = {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise dashboard_view_model.httpx.HTTPStatusError(
                    "status", request=None, response=self
                )

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            seen_urls.append(url)
            return FakeResponse({"name": "Feature/Foo"})

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    found, resolved, error, inconclusive = (
        dashboard_view_model._fetch_github_branch_exact(
            "ghp_test_token", "Octo/Repo", "Feature/Foo"
        )
    )

    assert found is True
    assert resolved == "Feature/Foo"
    assert error is None
    assert inconclusive is False
    # Slash-containing names stay path-safe without case folding.
    assert seen_urls == [
        "https://api.github.com/repos/Octo/Repo/branches/Feature/Foo"
    ]


def test_fetch_github_branch_exact_absent_only_when_repo_reachable(
    monkeypatch,
) -> None:
    class FakeResponse:
        def __init__(self, payload: object, status: int = 200) -> None:
            self._payload = payload
            self.status_code = status
            self.links = {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise dashboard_view_model.httpx.HTTPStatusError(
                    "status", request=None, response=self
                )

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            if "/branches/" in url:
                return FakeResponse({"message": "not found"}, status=404)
            return FakeResponse({"default_branch": "main"})

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    found, _resolved, error, inconclusive = (
        dashboard_view_model._fetch_github_branch_exact(
            "ghp_test_token", "Octo/Repo", "missing-branch"
        )
    )

    assert found is False
    assert error is None
    assert inconclusive is False


def test_fetch_github_branch_exact_inconclusive_when_repo_unreachable(
    monkeypatch,
) -> None:
    class FakeResponse:
        def __init__(self, payload: object, status: int = 200) -> None:
            self._payload = payload
            self.status_code = status
            self.links = {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise dashboard_view_model.httpx.HTTPStatusError(
                    "status", request=None, response=self
                )

        def json(self) -> object:
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            if "/branches/" in url:
                return FakeResponse({"message": "not found"}, status=404)
            return FakeResponse({"message": "denied"}, status=403)

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)

    found, _resolved, error, inconclusive = (
        dashboard_view_model._fetch_github_branch_exact(
            "ghp_test_token", "Octo/Repo", "missing-branch"
        )
    )

    assert found is False
    assert error == "GitHub branch lookup is unavailable."
    assert inconclusive is True


def test_branch_page_cache_scopes_by_repo_and_preserves_branch_case() -> None:
    # The raw page is keyed by repository + limit only: typing another
    # character must filter the already-loaded page locally instead of
    # re-downloading the same fixed first page.
    first = dashboard_view_model._github_branch_page_cache_key(
        "token", "Octo/Repo", 20
    )
    assert first == dashboard_view_model._github_branch_page_cache_key(
        "token", "octo/repo", 20
    )
    assert first != dashboard_view_model._github_branch_page_cache_key(
        "token", "Octo/Repo", 50
    )
    assert first != dashboard_view_model._github_branch_page_cache_key(
        "token", "Other/Repo", 20
    )
    resolve_upper = dashboard_view_model._github_branch_resolve_cache_key(
        "token", "Octo/Repo", "Feature/Foo"
    )
    resolve_lower = dashboard_view_model._github_branch_resolve_cache_key(
        "token", "Octo/Repo", "feature/foo"
    )
    assert resolve_upper != resolve_lower


def test_branch_page_cache_filters_locally_without_refetch(monkeypatch) -> None:
    dashboard_view_model._reset_branch_http_state_for_tests()
    calls: list[str] = []

    class FakeResponse:
        links: dict[str, object] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return [{"name": "main"}, {"name": "feature/one"}]

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> FakeResponse:
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)
    try:
        first, _, _, _ = dashboard_view_model._get_cached_github_branch_options(
            "tok", "Octo/Repo", "feat", 20
        )
        second, _, _, _ = dashboard_view_model._get_cached_github_branch_options(
            "tok", "Octo/Repo", "feature/o", 20
        )
        assert [o.value for o in first] == ["feature/one"]
        assert [o.value for o in second] == ["feature/one"]
        # One underlying page download serves both queries.
        assert calls == ["https://api.github.com/repos/Octo/Repo/branches"] * 1
    finally:
        dashboard_view_model._reset_branch_http_state_for_tests()


def test_resolve_never_fetches_metadata(monkeypatch) -> None:
    dashboard_view_model._reset_branch_http_state_for_tests()
    calls: list[str] = []

    class FakeResponse:
        status_code = 200
        links: dict[str, object] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return {"name": "main"}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> FakeResponse:
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr(dashboard_view_model.httpx, "Client", FakeClient)
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    try:
        payload = dashboard_view_model.resolve_repository_branch(
            "Octo/Repo", "main"
        )
        assert payload["found"] is True
        # Exactly one exact-branch request; no metadata dependency.
        assert calls == ["https://api.github.com/repos/Octo/Repo/branches/main"]
        assert payload["defaultBranch"] is None
    finally:
        dashboard_view_model._reset_branch_http_state_for_tests()


def test_branch_cache_evicts_oldest_entries() -> None:
    cache: dict[str, int] = {}
    for index in range(
        dashboard_view_model._BRANCH_CACHE_MAX_ENTRIES + 50
    ):
        dashboard_view_model._bounded_cache_put(cache, f"key-{index}", index)

    assert len(cache) == dashboard_view_model._BRANCH_CACHE_MAX_ENTRIES
    assert "key-0" not in cache


def test_clamp_branch_suggestion_limit_bounds() -> None:
    assert dashboard_view_model._clamp_branch_suggestion_limit(999) == 50
    assert dashboard_view_model._clamp_branch_suggestion_limit(-5) == 1
    assert (
        dashboard_view_model._clamp_branch_suggestion_limit("bad")
        == dashboard_view_model._BRANCH_SUGGESTION_DEFAULT_LIMIT
    )
    assert dashboard_view_model._clamp_branch_suggestion_limit(25) == 25


def test_resolve_repository_branch_rejects_invalid_repository(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)

    payload = dashboard_view_model.resolve_repository_branch(
        "not-a-repo", "main"
    )

    assert payload["found"] is False
    assert payload["inconclusive"] is True


def test_build_repository_branch_metadata_returns_default_without_branches(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.github, "github_token", "ghp_test_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_repository_default_branch",
        lambda token, repository: ("main", None),
    )

    payload = dashboard_view_model.build_repository_branch_metadata("Octo/Repo")

    assert payload == {"defaultBranch": "main", "error": None}


@pytest.mark.asyncio
async def test_async_branch_lookup_keeps_event_loop_responsive(
    monkeypatch,
) -> None:
    """A delayed upstream lookup must not block unrelated async work."""

    ticks: list[int] = []

    async def ticker() -> None:
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks.append(1)

    class FakeResponse:
        links: dict[str, object] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return {"default_branch": "main"}

    class FakeBranchResponse(FakeResponse):
        def json(self) -> object:
            return [{"name": "main"}]

    class FakeAsyncClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def get(
            self,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            params: dict[str, int] | None = None,
        ) -> FakeResponse:
            await asyncio.sleep(0.05)
            assert url.endswith("/branches")
            return FakeBranchResponse()

    def forbidden_sync_client(**kwargs: object) -> object:
        raise AssertionError("async path must not use the blocking client")

    dashboard_view_model._reset_branch_http_state_for_tests()
    monkeypatch.setattr(
        dashboard_view_model.httpx, "AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr(
        dashboard_view_model.httpx, "Client", forbidden_sync_client
    )
    try:
        ticker_task = asyncio.create_task(ticker())
        options, error, default_branch, _has_more = (
            await dashboard_view_model._fetch_github_branch_options_async(
                "ghp_test_token", "Octo/Repo"
            )
        )
        _ = await ticker_task

        assert [option.value for option in options] == ["main"]
        assert error is None
        # Suggestion search is metadata-free even on the async path.
        assert default_branch is None
        assert len(ticks) == 5
    finally:
        dashboard_view_model._reset_branch_http_state_for_tests()

def test_build_repository_branch_options_sanitizes_errors(monkeypatch) -> None:
    monkeypatch.setattr(settings.github, "github_token", "ghp_secret_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_github_branch_options",
        lambda token, repository, query="", limit=20: (
            [],
            "GitHub failed with ghp_secret_token",
            None,
            False,
        ),
    )
    monkeypatch.setattr(
        dashboard_view_model,
        "_get_cached_repository_default_branch",
        lambda token, repository: ("main", None),
    )

    payload = dashboard_view_model.build_repository_branch_options("Octo/Repo")

    assert payload["items"] == []
    assert payload["error"] == "GitHub branch lookup is unavailable."
    assert "ghp_secret_token" not in payload["error"]
    # Independently successful metadata survives the failed suggestion page.
    assert payload["defaultBranch"] == "main"

def test_build_runtime_config_uses_repo_runtime_model_defaults(monkeypatch) -> None:
    monkeypatch.delenv("MOONMIND_CODEX_MODEL", raising=False)
    monkeypatch.delenv("CODEX_MODEL", raising=False)
    monkeypatch.delenv("MOONMIND_CLAUDE_MODEL", raising=False)
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)
    monkeypatch.setattr(settings.workflow, "codex_model", None)
    monkeypatch.setattr(settings.workflow, "codex_effort", None)

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["defaultModelByRuntime"]["codex_cli"] == "gpt-5.5"
    assert config["system"]["defaultModelByRuntime"]["claude_code"] == "claude-opus-4-8"

def test_normalize_status_maps_temporal_waits_to_awaiting_action() -> None:
    assert dashboard_view_model.normalize_status("temporal", "awaiting_external") == "awaiting_action"

def test_build_runtime_config_includes_claude_without_api_key(monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["supportedRuntimes"] == [
        "omnigent",
        "codex_cli",
        "claude_code",
    ]

def test_build_runtime_config_uses_temporal_dashboard_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", False)
    monkeypatch.setattr(settings.temporal_dashboard, "debug_fields_enabled", True)

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["features"]["temporalDashboard"] == {
        "actionsEnabled": True,
        "submitEnabled": True,
        "temporalWorkflowEditing": False,
        "debugFieldsEnabled": True,
        "workspaceShellEnabled": True,
    }
    assert "temporal" not in config["system"]["supportedRuntimes"]

def test_build_runtime_config_temporal_routes_are_fixed(monkeypatch) -> None:
    monkeypatch.setenv("TEMPORAL_DASHBOARD_LIST_ENDPOINT", "/api/temporal/executions")
    monkeypatch.setenv(
        "TEMPORAL_DASHBOARD_DETAIL_ENDPOINT", "/gateway/api/executions/{workflowId}"
    )
    monkeypatch.setattr(
        settings, "temporal_dashboard", TemporalDashboardSettings(_env_file=None)
    )

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["sources"]["temporal"] == {
        "list": "/api/executions",
        "create": "/api/executions",
        "detail": "/api/executions/{workflowId}",
        "steps": "/api/executions/{workflowId}/steps",
        "update": "/api/executions/{workflowId}/update",
        "signal": "/api/executions/{workflowId}/signal",
        "cancel": "/api/executions/{workflowId}/cancel",
        "artifacts": "/api/executions/{namespace}/{workflowId}/{temporalRunId}/artifacts",
        "artifactCreate": "/api/artifacts",
        "artifactMetadata": "/api/artifacts/{artifactId}",
        "artifactPresignDownload": "/api/artifacts/{artifactId}/presign-download",
        "artifactDownload": "/api/artifacts/{artifactId}/download",
    }
    config["sources"]["temporal"]["list"] = "/changed"
    assert dashboard_view_model.TEMPORAL_SOURCE_ROUTES["list"] == "/api/executions"

def test_build_runtime_config_never_advertises_retired_jules(monkeypatch) -> None:
    monkeypatch.setenv("JULES_ENABLED", "true")
    monkeypatch.setenv("JULES_API_URL", "https://jules.example.test")
    monkeypatch.setenv("JULES_API_KEY", "test-key")

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert config["system"]["supportedRuntimes"] == [
        "omnigent",
        "codex_cli",
        "claude_code",
    ]
    assert "jules" not in config["system"]["supportedWorkerRuntimes"]

def test_build_runtime_config_log_streaming_enabled_by_default() -> None:
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert config["features"]["logStreamingEnabled"] is True

def test_build_runtime_config_log_streaming_disabled_via_env(monkeypatch) -> None:
    monkeypatch.setenv("MOONMIND_LOG_STREAMING_ENABLED", "false")
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert config["features"]["logStreamingEnabled"] is False

def test_build_live_logs_feature_config_has_no_timeline_or_history_switches(
    monkeypatch,
) -> None:
    """#5340: structured history always loads and the session timeline was
    removed, so log streaming is the only Live Logs switch."""

    monkeypatch.setenv("MOONMIND_LOG_STREAMING_ENABLED", "true")

    config = dashboard_view_model.build_runtime_config("/workflows")

    assert dashboard_view_model.build_live_logs_feature_config() == {
        "logStreamingEnabled": True,
    }
    assert not {
        "liveLogsSessionTimelineEnabled",
        "liveLogsSessionTimelineRollout",
        "liveLogsStructuredHistoryEnabled",
    } & set(config["features"])

def test_build_runtime_config_omits_temporal_live_session_endpoint() -> None:
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert "liveSession" not in config["sources"]["temporal"]

# ---------------------------------------------------------------------------
# T024: Run-index pagination and shared visibility totals
# ---------------------------------------------------------------------------

def test_runtime_config_omits_retired_manifest_status_endpoint() -> None:
    """Retired manifest-status link must be absent from the boot payload.

    MoonLadderStudios/MoonMind#4187: the native Manifest product is retired
    and GET /api/executions/{workflowId}/manifest-status is removed. The
    served boot payload must not advertise the removed route; historical
    manifest_ref reads stay served through the execution projections.
    """
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert "manifestStatus" not in config["sources"]["temporal"]


def test_runtime_config_omits_retired_manifest_nodes_endpoint() -> None:
    """Retired manifest-nodes link must be absent from the boot payload.

    MoonLadderStudios/MoonMind#4187: the native Manifest product is retired
    and GET /api/executions/{workflowId}/manifest-nodes is removed. The
    served boot payload must not advertise the removed route; historical
    manifestArtifactRef reads stay served through the execution
    projections.
    """
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert "manifestNodes" not in config["sources"]["temporal"]

def test_normalize_status_maps_manifest_ingest_states() -> None:
    """Manifest-ingest-specific temporal states should map correctly."""
    assert dashboard_view_model.normalize_status("temporal", "executing") == "running"
    assert dashboard_view_model.normalize_status("temporal", "planning") == "running"
    assert dashboard_view_model.normalize_status("temporal", "canceled") == "canceled"
    assert dashboard_view_model.normalize_status("temporal", "awaiting_external") == "awaiting_action"

def test_runtime_config_temporal_update_endpoint_for_manifest_updates() -> None:
    """The update endpoint used for manifest SetConcurrency/Pause/Resume must exist."""
    config = dashboard_view_model.build_runtime_config("/workflows")
    assert (
        config["sources"]["temporal"]["update"]
        == "/api/executions/{workflowId}/update"
    )

def test_normalize_status_maps_temporal_awaiting_slot_to_queued() -> None:
    """awaiting_slot (auth-slot wait) should map to queued on the dashboard."""
    assert dashboard_view_model.normalize_status("temporal", "awaiting_slot") == "queued"

def test_normalize_status_maps_temporal_waiting_on_dependencies_to_waiting() -> None:
    """waiting_on_dependencies should map to waiting on the dashboard."""
    assert dashboard_view_model.normalize_status("temporal", "waiting_on_dependencies") == "waiting"


def test_build_runtime_config_runtime_override_wins_over_settings(monkeypatch) -> None:
    """An effective workflow.default_runtime override should win over settings."""

    monkeypatch.delenv("MOONMIND_WORKER_RUNTIME", raising=False)
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")

    config = dashboard_view_model.build_runtime_config(
        "/workflows/new",
        default_runtime_override="claude_code",
    )

    assert config["system"]["defaultRuntime"] == "claude_code"


def test_build_runtime_config_runtime_override_ignored_when_unsupported(
    monkeypatch,
) -> None:
    """Unsupported runtime overrides fall back to env/settings resolution."""

    monkeypatch.delenv("MOONMIND_WORKER_RUNTIME", raising=False)
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")

    config = dashboard_view_model.build_runtime_config(
        "/workflows/new",
        default_runtime_override="not_a_real_runtime",
    )

    assert config["system"]["defaultRuntime"] == "codex_cli"


def test_build_runtime_config_includes_provider_profile_ref_when_set() -> None:
    """A non-empty provider profile ref appears under system.providerProfiles."""

    config = dashboard_view_model.build_runtime_config(
        "/workflows/new",
        default_provider_profile_ref="claude-anthropic",
    )

    assert (
        config["system"]["providerProfiles"]["defaultProfileRef"]
        == "claude-anthropic"
    )


def test_build_runtime_config_omits_provider_profile_ref_when_blank() -> None:
    """Blank/whitespace refs are omitted so the frontend keeps its is_default fallback."""

    config = dashboard_view_model.build_runtime_config(
        "/workflows/new",
        default_provider_profile_ref="   ",
    )

    assert "defaultProfileRef" not in config["system"]["providerProfiles"]


def _effective(value: Any, *, diagnostics: list[SettingDiagnostic] | None = None) -> EffectiveSettingValue:
    return EffectiveSettingValue(
        key="workflow.default_provider_profile_ref",
        value=value,
        source="instance_override",
        source_explanation="instance override",
        apply_mode="next_launch",
        activation_state="pending_next_boundary",
        active=False,
        diagnostics=diagnostics or [],
    )


def _runtime_effective(value: Any) -> EffectiveSettingValue:
    return EffectiveSettingValue(
        key="workflow.default_runtime",
        value=value,
        source="instance_override",
        source_explanation="instance override",
        apply_mode="next_workflow",
        activation_state="pending_next_boundary",
        active=False,
    )


def _publish_effective(value: Any) -> EffectiveSettingValue:
    return EffectiveSettingValue(
        key="workflow.default_publish_mode",
        value=value,
        source="instance_override",
        source_explanation="instance override",
        apply_mode="next_workflow",
        activation_state="pending_next_boundary",
        active=False,
    )


@pytest.mark.asyncio
async def test_resolve_dashboard_runtime_config_propagates_overrides() -> None:
    """Effective settings flow into build_runtime_config for the route layer."""

    fake_session = object()

    async def fake_effective_value_async(self, key):
        if key == "workflow.default_runtime":
            return _runtime_effective("claude_code")
        if key == "workflow.default_publish_mode":
            return _publish_effective("branch")
        if key == "workflow.default_provider_profile_ref":
            return _effective("claude-anthropic")
        raise AssertionError(f"unexpected key: {key}")

    with patch(
        "api_service.services.settings_catalog.SettingsCatalogService.effective_value_async",
        new=fake_effective_value_async,
    ):
        config = await dashboard_view_model.resolve_dashboard_runtime_config(
            "/workflows/new", session=fake_session
        )

    assert config["system"]["defaultRuntime"] == "claude_code"
    assert config["system"]["defaultPublishMode"] == "branch"
    assert (
        config["system"]["providerProfiles"]["defaultProfileRef"] == "claude-anthropic"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diagnostic_code", ["provider_profile_not_found", "provider_profile_disabled"]
)
async def test_resolve_dashboard_runtime_config_drops_invalid_profile_ref(
    diagnostic_code,
) -> None:
    """Provider profile diagnostics flag missing/disabled refs; we omit them."""

    fake_session = object()

    async def fake_effective_value_async(self, key):
        if key == "workflow.default_runtime":
            return _runtime_effective(None)
        if key == "workflow.default_publish_mode":
            return _publish_effective(None)
        if key == "workflow.default_provider_profile_ref":
            return _effective(
                "stale-profile",
                diagnostics=[
                    SettingDiagnostic(
                        code=diagnostic_code,
                        message="Unavailable",
                        severity="error",
                    )
                ],
            )
        raise AssertionError(f"unexpected key: {key}")

    with patch(
        "api_service.services.settings_catalog.SettingsCatalogService.effective_value_async",
        new=fake_effective_value_async,
    ):
        config = await dashboard_view_model.resolve_dashboard_runtime_config(
            "/workflows/new", session=fake_session
        )

    assert "defaultProfileRef" not in config["system"]["providerProfiles"]


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_mode", ["none", "branch"])
async def test_saved_default_publish_mode_reaches_create_boot_payload(
    tmp_path, monkeypatch, saved_mode
) -> None:
    """MoonLadderStudios/MoonMind#5514: Create preselects the saved publish mode."""

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api_service.api.routers import settings as settings_router
    from api_service.auth_providers import get_instance_access
    from api_service.db import base as db_base
    from api_service.db.models import Base
    from moonmind.security.operator_admission import OperatorAdmission

    monkeypatch.setattr(settings.workflow, "default_publish_mode", "pr")
    monkeypatch.setattr(settings.github, "github_token", None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/settings.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_base, "async_session_maker", session_maker)
    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/v1")
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.patch(
                "/api/v1/settings",
                json={
                    "changes": {"workflow.default_publish_mode": saved_mode},
                    "expected_versions": {"workflow.default_publish_mode": 1},
                },
            )
        assert response.status_code == 200, response.text

        async with session_maker() as session:
            config = await dashboard_view_model.resolve_dashboard_runtime_config(
                "/workflows/new", session=session
            )
    finally:
        await engine.dispose()

    assert config["system"]["defaultPublishMode"] == saved_mode


@pytest.mark.asyncio
async def test_resolve_dashboard_runtime_config_no_session_falls_back() -> None:
    """Without a session, the resolver returns the legacy build_runtime_config result."""

    config = await dashboard_view_model.resolve_dashboard_runtime_config(
        "/workflows/new", session=None
    )

    # Default config still has providerProfiles but no defaultProfileRef.
    assert "defaultProfileRef" not in config["system"]["providerProfiles"]


@pytest.mark.asyncio
async def test_resolve_dashboard_runtime_config_keeps_event_loop_free_during_discovery(
    monkeypatch,
) -> None:
    """Repository discovery is blocking GitHub HTTP. The single API event loop
    must keep serving branch lookups while /api/ui/info waits on it."""

    started = threading.Event()
    release = threading.Event()

    def slow_discovery(token: str):
        started.set()
        release.wait(timeout=2)
        return [], None

    monkeypatch.setattr(settings.github, "github_token", "ghp_loop_token")
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(
        dashboard_view_model, "_GITHUB_REPOSITORY_OPTIONS_CACHE", {}
    )
    monkeypatch.setattr(
        dashboard_view_model, "_fetch_github_repository_options", slow_discovery
    )

    config_task = asyncio.create_task(
        dashboard_view_model.resolve_dashboard_runtime_config(
            "/workflows/new", session=None
        )
    )
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)

    assert started.is_set()
    # The loop got control back while discovery is still in flight.
    assert not config_task.done()
    release.set()
    config = await asyncio.wait_for(config_task, timeout=5)
    assert config["system"]["repositoryOptions"]["error"] is None
