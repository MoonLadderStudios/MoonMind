"""Service helpers for listing and expanding presets."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import math
import re
import shlex
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import yaml
from jinja2 import StrictUndefined, TemplateError, UndefinedError, nodes
from jinja2.sandbox import SandboxedEnvironment
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.models import (
    Preset,
    PresetFavorite,
    PresetRecent,
    PresetReleaseStatus,
)
from moonmind.capabilities.input_contracts import (
    CapabilityInputOwner,
    capability_contract_from_legacy_inputs,
    contains_unsafe_capability_default,
    normalize_capability_input_contract,
)
from moonmind.config.settings import settings
from moonmind.runtime_intent import (
    RuntimeIntentValidationError,
    validate_model_selection_authoring,
    validate_runtime_tier_intent,
)
from moonmind.security.secret_shapes import SECRET_MATERIAL_PATTERN
from moonmind.workflows.checkpoint_branches import (
    CheckpointBranchGitBindingError,
    _validate_work_branch,
)
from moonmind.workflows.executions.preset_readiness import SavedPresetCapabilitiesInput
from moonmind.workflows.temporal.remediation_loop import (
    RemediationLoopSpec,
    ToolDescriptor,
    tool_descriptor_selected_skill,
    validate_remediation_loop_agent_instructions,
)

_FORBIDDEN_STEP_KEYS = frozenset(
    {
        "bash",
        "runtime",
        "targetRuntime",
        "target_runtime",
        "model",
        "effort",
        "repository",
        "repo",
        "git",
        "publish",
        "container",
        "command",
        "cmd",
        "script",
        "shell",
    }
)
_SUPPORTED_INPUT_TYPES = frozenset(
    {
        "text",
        "textarea",
        "markdown",
        "enum",
        "boolean",
        "user",
        "team",
        "repo_path",
        "jira_board",
    }
)
_JIRA_BREAKDOWN_SLUG = "jira-breakdown"
_JIRA_BREAKDOWN_IMPLEMENT_SLUG = "jira-breakdown-implement"
_JIRA_BREAKDOWN_COMPOSITE_SLUGS = frozenset({_JIRA_BREAKDOWN_IMPLEMENT_SLUG})
_GITHUB_ISSUE_BREAKDOWN_SLUGS = frozenset({"github-issue-breakdown-implement"})
_JIRA_BREAKDOWN_PROJECT_DEFAULT_SLUGS = frozenset(
    {
        _JIRA_BREAKDOWN_SLUG,
        _JIRA_BREAKDOWN_IMPLEMENT_SLUG,
    }
)
_JIRA_BREAKDOWN_PROJECT_INPUT = "jira_project_key"
_JIRA_BREAKDOWN_REPLACEABLE_PROJECT_DEFAULTS = frozenset({"TOOL", "MM"})
_JIRA_BREAKDOWN_SOURCE_INPUTS = (
    "source_design_path",
    "source_issue_key",
    "feature_request",
)
_GITHUB_ISSUE_BREAKDOWN_SOURCE_INPUTS = (
    "source_design_path",
    "feature_request",
)
_SLUG_PATTERN = re.compile(r"[^a-z0-9-]+")
_NATIVE_SCALAR_TEMPLATE_PATTERN = re.compile(r"^\{\{.*\}\}$", re.DOTALL)
_SECRET_LIKE_KEY_PATTERN = re.compile(
    r"(authorization|cookie|password|secret|token|api[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)
_SECRET_LIKE_VALUE_PATTERN = re.compile(
    SECRET_MATERIAL_PATTERN.pattern
    + r"|(?i:token=|password=|authorization[ \t]*:[ \t]*bearer[ \t]+\S+)"
)
_STEP_RESERVED_KEYS = frozenset(
    {
        "id",
        "kind",
        "source",
        "type",
        "title",
        "slug",
        "version",
        "alias",
        "inputMapping",
        "input_mapping",
        "originalStepId",
        "instructions",
        "tool",
        "skill",
        "skills",
        "preset",
        "annotations",
    }
)
_INCLUDE_STEP_KEYS = frozenset(
    {
        "kind",
        "slug",
        "alias",
        "inputMapping",
        "input_mapping",
        "annotations",
    }
)
_STEP_KIND = "step"
_INCLUDE_KIND = "include"
# Derives the steps of one retained, digest-identified security plan: each
# launchable planned job includes its existing technical preset, followed by
# the concluding security.assess. The only kind that reads an artifact.
_SECURITY_PLAN_RUN_KIND = "security-plan-run"
_SECURITY_PLAN_RUN_KEYS = frozenset(
    {
        "kind",
        "planRef",
        "assessmentRef",
        "launchBindings",
        "excludedJobs",
        "previousAssessmentRef",
    }
)
_STEP_KINDS = (_STEP_KIND, _INCLUDE_KIND, _SECURITY_PLAN_RUN_KIND)
_STEP_TYPE_TOOL = "tool"
_STEP_TYPE_SKILL = "skill"
_STEP_TYPE_PRESET = "preset"
_BATCH_WORKFLOWS_SLUG = "batch-workflows"
_BATCH_GITHUB_WORKFLOWS_SLUG = "batch-github-workflows"
_REMOVED_BATCH_WORKFLOWS_INPUTS = frozenset({"target_preset_version"})
_SKILL_METADATA_KEYS = frozenset(
    {"context", "permissions", "autonomy", "runtime", "allowedTools"}
)
_TOOL_METADATA_KEYS = frozenset(
    {
        "requiredAuthorization",
        "requiredCapabilities",
        "sideEffectPolicy",
        "retryPolicy",
        "execution",
        "validation",
    }
)
_COMMAND_TOOL_MARKERS = ("command", "shell", "bash")
_CHECKPOINT_BRANCHING_SUPPORTED_TRIGGERS = frozenset(
    {
        "gate_additional_work_needed",
        "failed_step",
        "operator_requested",
    }
)
_CHECKPOINT_BRANCHING_WORKSPACE_POLICIES = frozenset(
    {
        "restore_pre_execution",
        "apply_previous_execution_diff_to_clean_baseline",
        "start_from_last_passed_commit",
        "fresh_branch_from_source",
    }
)
_CHECKPOINT_BRANCHING_RUNTIME_CONTEXT_POLICIES = frozenset(
    {
        "fresh_agent_run",
        "reuse_session_new_epoch",
        "reuse_session_same_epoch",
    }
)
_CHECKPOINT_BRANCHING_SIDE_EFFECT_POLICIES = frozenset(
    {
        "isolated",
        "none",
    }
)
logger = logging.getLogger(__name__)


class PresetError(RuntimeError):
    """Base error for preset catalog operations."""


class PresetNotFoundError(PresetError):
    """Raised when a template or version is missing."""


class PresetValidationError(PresetError):
    """Raised when template payloads fail validation."""

    def __init__(
        self, message: str, *, errors: list[dict[str, Any]] | None = None
    ) -> None:
        super().__init__(message)
        self.errors = errors or []


class PresetConflictError(PresetError):
    """Raised when uniqueness constraints are violated."""


@dataclass(slots=True)
class ExpandOptions:
    """Options provided when expanding template steps."""

    should_enforce_step_limit: bool = True
    #: The caller's artifact read authority. Only a security plan run reads an
    #: artifact (the retained plan); without this authority it is refused.
    artifact_access: Any = None
    #: A read-only View steps preview is not an application of the preset, so
    #: it leaves the operator's recently-applied ordering unchanged.
    records_recent_use: bool = True


def _template_max_step_count(steps: list[dict[str, Any]]) -> int:
    from moonmind.security.security_plan import MAX_PLAN_JOBS

    count = max(25, len(steps))
    if any(step.get("kind") == _SECURITY_PLAN_RUN_KIND for step in steps):
        # Every planned job plus the concluding step.
        count = max(count, len(steps) + MAX_PLAN_JOBS)
    return count


def _normalize_slug(value: str) -> str:
    normalized = _SLUG_PATTERN.sub("-", str(value or "").strip().lower()).strip("-")
    if not normalized:
        raise PresetValidationError("Template slug is required.")
    if len(normalized) > 128:
        raise PresetValidationError("Template slug exceeds max length (128).")
    return normalized


def _normalize_tag_list(values: list[Any] | None) -> list[str]:
    if values is None:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        tag = str(raw or "").strip().lower()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
    return normalized


def _normalize_capabilities(values: list[Any] | None) -> list[str]:
    if values is None:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        capability = str(raw or "").strip().lower()
        if not capability or capability in seen:
            continue
        seen.add(capability)
        normalized.append(capability)
    return normalized


def _extract_step_capabilities(step: dict[str, Any]) -> list[str]:
    skill = step.get("skill")
    if not isinstance(skill, dict):
        return []
    caps = skill.get("requiredCapabilities")
    if not isinstance(caps, list):
        return []
    return _normalize_capabilities(caps)


def _normalize_step_type(raw_step: Mapping[str, Any], *, index: int) -> str:
    raw_type = raw_step.get("type")
    if raw_type is None or str(raw_type).strip() == "":
        return _STEP_TYPE_SKILL
    step_type = str(raw_type).strip().lower()
    if step_type not in {_STEP_TYPE_TOOL, _STEP_TYPE_SKILL, _STEP_TYPE_PRESET}:
        raise PresetValidationError(
            f"Step {index} type must be one of: tool, skill, preset."
        )
    return step_type


def _step_validation_error(
    *,
    index: int,
    path: str,
    message: str,
    code: str = "invalid",
    recoverable: bool = True,
) -> PresetValidationError:
    return PresetValidationError(
        message,
        errors=[
            {
                "path": f"steps[{index - 1}].{path}",
                "message": message,
                "code": code,
                "recoverable": recoverable,
            }
        ],
    )


def _include_tree_error(
    *,
    message: str,
    code: str,
    include_path: list[str],
    recoverable: bool = True,
) -> PresetValidationError:
    return PresetValidationError(
        message,
        errors=[
            {
                "path": "preset.includeTree",
                "message": message,
                "code": code,
                "includePath": list(include_path),
                "recoverable": recoverable,
            }
        ],
    )


def _source_original_step_id(rendered: Mapping[str, Any]) -> str | None:
    explicit = str(rendered.get("originalStepId") or "").strip()
    if explicit:
        return explicit
    step_id = str(rendered.get("id") or "").strip()
    return step_id or None


def _has_substantive_tool_metadata(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping | list | tuple | set):
        return bool(value)
    return True


def _normalize_tool_payload(raw_tool: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(raw_tool, Mapping):
        raise PresetValidationError(
            f"Step {index} Tool step requires a tool payload object."
        )
    raw_tool = dict(raw_tool)
    raw_tool.pop("version", None)
    raw_tool.pop("toolVersion", None)
    tool_id = str(raw_tool.get("id") or raw_tool.get("name") or "").strip()
    if not tool_id:
        raise PresetValidationError(f"Step {index} tool.id or tool.name is required.")
    inputs = raw_tool.get("inputs")
    args = raw_tool.get("args")
    if inputs is None or (
        isinstance(inputs, Mapping) and not inputs and args is not None
    ):
        inputs = raw_tool.get("args")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, Mapping):
        raise PresetValidationError(
            f"Step {index} tool.inputs must be an object when provided."
        )
    tool_payload: dict[str, Any] = {"id": tool_id, "inputs": dict(inputs)}
    caps = raw_tool.get("requiredCapabilities")
    if caps is not None:
        if not isinstance(caps, list):
            raise PresetValidationError(
                f"Step {index} tool.requiredCapabilities must be a list."
            )
        normalized_caps = _normalize_capabilities(caps)
        if normalized_caps:
            tool_payload["requiredCapabilities"] = normalized_caps
    for key in _TOOL_METADATA_KEYS - {"requiredCapabilities"}:
        value = raw_tool.get(key)
        if value is not None:
            tool_payload[key] = value
    if any(marker in tool_id.lower() for marker in _COMMAND_TOOL_MARKERS):
        has_policy_metadata = any(
            _has_substantive_tool_metadata(tool_payload.get(key))
            for key in ("sideEffectPolicy", "validation")
        )
        if not tool_payload["inputs"] or not has_policy_metadata:
            raise PresetValidationError(
                f"Step {index} command-like Tool steps require bounded inputs and policy metadata."
            )
    return tool_payload


def _normalize_skill_payload(raw_skill: Any, *, index: int) -> dict[str, Any]:
    if raw_skill is None:
        return {"id": "auto", "args": {}}
    if not isinstance(raw_skill, Mapping):
        raise PresetValidationError(
            f"Step {index} skill must be an object when provided."
        )
    skill_id = str(raw_skill.get("id") or "auto").strip() or "auto"
    skill_args = raw_skill.get("args")
    if skill_args is None:
        skill_args = {}
    if not isinstance(skill_args, Mapping):
        raise PresetValidationError(
            f"Step {index} skill.args must be an object when provided."
        )
    skill_payload: dict[str, Any] = {"id": skill_id, "args": dict(skill_args)}
    caps = raw_skill.get("requiredCapabilities")
    if caps is not None:
        if not isinstance(caps, list):
            raise PresetValidationError(
                f"Step {index} skill.requiredCapabilities must be a list."
            )
        normalized_caps = _normalize_capabilities(caps)
        if normalized_caps:
            skill_payload["requiredCapabilities"] = normalized_caps
    for key in _SKILL_METADATA_KEYS:
        value = raw_skill.get(key)
        if value is not None:
            if not isinstance(value, Mapping) and key in {
                "context",
                "permissions",
                "autonomy",
                "runtime",
            }:
                raise PresetValidationError(
                    f"Step {index} skill.{key} must be an object when provided."
                )
            if key == "runtime":
                try:
                    skill_payload[key] = validate_runtime_tier_intent(
                        value,
                        field_name=f"steps[{index - 1}].skill.runtime",
                    )
                except RuntimeIntentValidationError as exc:
                    raise PresetValidationError(str(exc)) from exc
            else:
                skill_payload[key] = dict(value)
    return skill_payload


def _promote_skill_runtime(step_payload: dict[str, Any]) -> None:
    skill_payload = step_payload.get("skill")
    if not isinstance(skill_payload, Mapping):
        return
    skill_runtime = skill_payload.get("runtime")
    if not isinstance(skill_runtime, Mapping):
        return
    step_runtime = (
        dict(step_payload.get("runtime"))
        if isinstance(step_payload.get("runtime"), Mapping)
        else {}
    )
    for key, value in skill_runtime.items():
        step_runtime.setdefault(key, value)
    if step_runtime:
        step_payload["runtime"] = step_runtime


def _normalize_preset_payload(raw_preset: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(raw_preset, Mapping):
        raise _step_validation_error(
            index=index,
            path="preset",
            message="Preset steps require a preset payload object.",
            code="required",
        )
    raw_preset = dict(raw_preset)
    if raw_preset.get("scope") or raw_preset.get("scopeRef"):
        raise PresetValidationError(
            "Preset composition no longer accepts human scope; select an instance preset."
        )
    raw_preset.pop("version", None)
    raw_preset.pop("presetVersion", None)
    preset_slug = str(raw_preset.get("slug") or raw_preset.get("id") or "").strip()
    if not preset_slug:
        raise _step_validation_error(
            index=index,
            path="preset.slug",
            message="Preset steps require preset.slug or preset.id.",
            code="required",
        )
    inputs = raw_preset.get("inputs", raw_preset.get("inputMapping", {}))
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, Mapping):
        raise _step_validation_error(
            index=index,
            path="preset.inputs",
            message="Preset step inputs must be an object when provided.",
        )
    preset_payload: dict[str, Any] = {
        "slug": _normalize_slug(preset_slug),
        "inputs": dict(inputs),
    }
    return preset_payload


def _preset_step_to_include(
    raw_step: Mapping[str, Any], *, index: int
) -> dict[str, Any]:
    preset = _normalize_preset_payload(raw_step.get("preset"), index=index)
    alias_source = (
        raw_step.get("alias")
        or raw_step.get("id")
        or raw_step.get("title")
        or preset["slug"]
    )
    include_payload: dict[str, Any] = {
        "kind": _INCLUDE_KIND,
        "slug": preset["slug"],
        "alias": _normalize_slug(str(alias_source)),
        "inputMapping": dict(preset["inputs"]),
    }
    annotations = raw_step.get("annotations")
    if annotations is not None:
        include_payload["annotations"] = annotations
    return include_payload


def _declared_include(
    step: Mapping[str, Any], *, index: int
) -> tuple[Mapping[str, Any] | None, str]:
    """Return a stored step's include and the field that names its target."""
    kind = str(step.get("kind") or _STEP_KIND).strip().lower()
    if kind == _INCLUDE_KIND:
        return step, "slug"
    if (
        kind == _STEP_KIND
        and str(step.get("type") or "").strip().lower() == _STEP_TYPE_PRESET
    ):
        return _preset_step_to_include(step, index=index), "preset.slug"
    return None, ""


def _is_dynamic_reference(name: str) -> bool:
    # A templated name is a dynamic declaration that expansion resolves.
    return "{{" in name or "{%" in name


def _remediation_loop_skills(step: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return ``(field, name)`` for each Skill a remediation loop selects.

    Admission collects both loop descriptors' selected Skills (except
    ``auto`` and native story Tools), so authoring checks the same names.
    Malformed loops are left to the loop contract's own validation.
    """
    from moonmind.workflows.skills.tool_definitions import STORY_OUTPUT_TASK_TOOLS

    annotations = step.get("annotations")
    loop = (
        annotations.get("remediationLoop") if isinstance(annotations, Mapping) else None
    )
    if not isinstance(loop, Mapping) or loop.get("kind") != "remediation_loop":
        return []
    skills: list[tuple[str, str]] = []
    for descriptor_field in ("remediationTool", "verificationTool"):
        try:
            descriptor = ToolDescriptor.model_validate(loop.get(descriptor_field))
        except ValueError:
            continue
        name = tool_descriptor_selected_skill(descriptor)
        if (
            not name
            or _is_dynamic_reference(name)
            or name.lower() == "auto"
            or name.lower() in STORY_OUTPUT_TASK_TOOLS
        ):
            continue
        source = (
            "inputs.selectedSkill" if "selectedSkill" in descriptor.inputs else "name"
        )
        skills.append(
            (f"annotations.remediationLoop.{descriptor_field}.{source}", name)
        )
    return skills


def _step_references(definition: Preset) -> list[tuple[int, str, str, bool]]:
    """Return ``(step index, field, name, is_skill)`` for each named reference.

    Statically disabled steps, includes, templated names, and ``auto`` Skills
    resolve during expansion instead.
    """
    from moonmind.workflows.executions.execution_contract import (
        workflow_step_tool_name,
        workflow_step_tool_type,
    )

    references: list[tuple[int, str, str, bool]] = []
    for index, step in enumerate(definition.steps or [], start=1):
        if not _preset_step_enabled(step.get("enabled", True)):
            continue
        kind = str(step.get("kind") or _STEP_KIND).strip().lower()
        step_type = str(step.get("type") or "").strip().lower()
        if kind != _STEP_KIND or step_type == _STEP_TYPE_PRESET:
            continue
        name = workflow_step_tool_name(step)
        # Follow the planner: native Tools named in a skill block dispatch
        # as Tools, everything else launches an agent Skill.
        is_skill = workflow_step_tool_type(step) == "agent_runtime"
        if (
            name
            and not _is_dynamic_reference(name)
            and not (is_skill and name.lower() == "auto")
        ):
            field = "tool.id" if step_type == _STEP_TYPE_TOOL else "skill.id"
            references.append((index, field, name, is_skill))
        references.extend(
            (index, field, skill, True)
            for field, skill in _remediation_loop_skills(step)
        )
    return references


@functools.cache
def _native_tool_dispatcher() -> Any:
    """Collect worker Tool handlers through their own registration functions.

    Only names registered here, or a container job, dispatch: the worker has
    no fallback handler. Registering builds handlers without running them.
    """
    from moonmind.workflows.skills.deployment_execution import (
        register_deployment_update_tool_handler,
    )
    from moonmind.workflows.skills.deployment_overview import (
        register_deployment_overview_tool_handler,
    )
    from moonmind.workflows.skills.gitlab_merge_request import (
        register_gitlab_merge_request_tool_handler,
    )
    from moonmind.workflows.skills.github_dispatch import register_github_dispatch_tool_handler
    from moonmind.workflows.skills.ops_diagnostics_execution import (
        register_ops_diagnose_stack_tool_handler,
    )
    from moonmind.workflows.skills.security_assessment import (
        register_security_assessment_tool_handler,
    )
    from moonmind.workflows.skills.security_plan_tool import (
        register_security_plan_tool_handler,
    )
    from moonmind.workflows.skills.tool_dispatcher import ToolActivityDispatcher
    from moonmind.workflows.temporal.story_output_tools import (
        register_story_output_tool_handlers,
    )

    dispatcher = ToolActivityDispatcher()
    for register in (
        register_story_output_tool_handlers,
        register_security_assessment_tool_handler,
        register_security_plan_tool_handler,
        register_gitlab_merge_request_tool_handler,
        register_github_dispatch_tool_handler,
        register_deployment_update_tool_handler,
        register_ops_diagnose_stack_tool_handler,
        register_deployment_overview_tool_handler,
    ):
        register(dispatcher)
    return dispatcher


def _is_dispatchable_tool(name: str) -> bool:
    from moonmind.workloads.tool_bridge import is_container_job_tool

    return (
        is_container_job_tool(name)
        or _native_tool_dispatcher().registered_skill_handler(skill_name=name)
        is not None
    )


def _definition_validation_error(
    errors: list[dict[str, Any]], *, subject: str = ""
) -> PresetValidationError:
    message = str(errors[0]["message"])
    if remaining := len(errors) - 1:
        message = f"{message} ({remaining} more error{'s' if remaining > 1 else ''})"
    return PresetValidationError(f"{subject}{message}", errors=errors)


def _apply_security_plan_job_overlay(
    step: dict[str, Any], overlay: Mapping[str, Any]
) -> None:
    """Bind one expanded technical-preset step to its planned job."""
    step["annotations"] = {
        **dict(step.get("annotations") or {}),
        **overlay["annotations"],
    }
    skill = step.get("skill")
    if isinstance(skill, dict):
        skill["args"] = {**dict(skill.get("args") or {}), **overlay["args"]}
    step["instructions"] = f"{step['instructions']}\n\n{overlay['instructions']}"


def _slugify_from_title(title: str) -> str:
    return _normalize_slug(title)


def _hash_from_inputs(values: dict[str, Any]) -> str:
    normalized = repr(sorted(values.items())).encode("utf-8")
    return hashlib.sha1(normalized).hexdigest()[:8]


def _preset_digest(template: Preset) -> str:
    payload = json.dumps(
        {
            "slug": template.slug,
            "inputs": template.inputs_schema or [],
            "steps": template.steps or [],
            "annotations": template.annotations or {},
            "requiredCapabilities": template.required_capabilities or [],
            "maxStepCount": template.max_step_count,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _build_step_id(*, slug: str, index: int, inputs: dict[str, Any]) -> str:
    return f"tpl:{slug}:{index:02d}:{_hash_from_inputs(inputs)}"


def _template_path_label(*, slug: str, alias: str | None = None) -> str:
    label = slug
    if alias:
        return f"{alias}:{label}"
    return label


def _format_include_path(path: list[str]) -> str:
    return " -> ".join(path)


def _composition_capabilities(node: dict[str, Any]) -> list[str]:
    capabilities = list(node.get("requiredCapabilities") or [])
    for child in node.get("includes") or []:
        if isinstance(child, dict):
            capabilities.extend(_composition_capabilities(child))
    return _normalize_capabilities(capabilities)


def _authored_presets_from_composition(node: dict[str, Any]) -> list[dict[str, Any]]:
    presets: list[dict[str, Any]] = []

    def has_authored_preset_value(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value)
        if isinstance(value, (list, dict, tuple, set)):
            return bool(value)
        return True

    def visit(candidate: dict[str, Any]) -> None:
        entry: dict[str, Any] = {
            "presetSlug": str(candidate.get("slug") or "").strip(),
            "presetDigest": str(candidate.get("digest") or "").strip(),
            "includePath": [
                str(item).strip()
                for item in candidate.get("path") or []
                if str(item).strip()
            ],
        }
        alias = str(candidate.get("alias") or "").strip()
        if alias:
            entry["alias"] = alias
        input_mapping = candidate.get("inputMapping")
        if isinstance(input_mapping, Mapping) and input_mapping:
            entry["inputMapping"] = dict(input_mapping)
        presets.append(
            {
                key: value
                for key, value in entry.items()
                if has_authored_preset_value(value)
            }
        )
        for child in candidate.get("includes") or []:
            if isinstance(child, dict):
                visit(child)

    visit(node)
    return presets


def _render_value(
    env: SandboxedEnvironment,
    value: Any,
    *,
    variables: dict[str, Any],
    key: str | None = None,
) -> Any:
    if isinstance(value, str):
        try:
            native_template = bool(_NATIVE_SCALAR_TEMPLATE_PATTERN.match(value.strip()))
            parsed_body = env.parse(value.strip()).body if native_template else []
            if (
                len(parsed_body) == 1
                and isinstance(parsed_body[0], nodes.Output)
                and len(parsed_body[0].nodes) == 1
            ):
                native = env.compile_expression(
                    value.strip()[2:-2], undefined_to_none=False
                )(**variables)
                # Source strings are data, including whitespace and words such
                # as "false". Keep actual boolean/numeric rendering below.
                if isinstance(native, str):
                    return native
                if native is None or isinstance(native, (dict, list)):
                    return native
                rendered = str(native)
            else:
                rendered = env.from_string(value).render(**variables)
        except UndefinedError as exc:
            raise PresetValidationError(
                f"Template references an unknown variable: {exc}."
            ) from exc
        except TemplateError as exc:
            raise PresetValidationError(f"Template rendering failed: {exc}.") from exc
        stripped = rendered.strip()
        if native_template:
            lowered = stripped.lower()
            if lowered in {"true", "false"}:
                return lowered == "true"
            if key == "moonSpecRemediationMaxAttempts" and re.fullmatch(
                r"[+-]?\d+",
                stripped,
            ):
                return int(stripped)
        return stripped
    if isinstance(value, list):
        return [_render_value(env, item, variables=variables) for item in value]
    if isinstance(value, dict):
        return {
            str(item_key): _render_value(
                env,
                item,
                variables=variables,
                key=str(item_key),
            )
            for item_key, item in value.items()
        }
    return value


def _preset_step_enabled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value).strip().lower()
    if normalized in {
        "",
        "0",
        "false",
        "no",
        "off",
        "none",
        "null",
        "nil",
        "undefined",
    }:
        return False
    return True


def _validate_breakdown_source_inputs(
    *,
    slug: str,
    inputs: Mapping[str, Any],
) -> None:
    if slug in _JIRA_BREAKDOWN_PROJECT_DEFAULT_SLUGS:
        source_inputs = _JIRA_BREAKDOWN_SOURCE_INPUTS
        provider_label = "Jira"
        source_message = (
            "Provide a Source Document Path, Source Jira Issue Key, "
            "or Workflow Instructions."
        )
    elif slug in _GITHUB_ISSUE_BREAKDOWN_SLUGS:
        source_inputs = _GITHUB_ISSUE_BREAKDOWN_SOURCE_INPUTS
        provider_label = "GitHub issue"
        source_message = "Provide a Source Document Path or Workflow Instructions."
    else:
        return
    if any(str(inputs.get(name) or "").strip() for name in source_inputs):
        return
    raise PresetValidationError(
        f"{provider_label} breakdown presets require a source input.",
        errors=[
            {
                "path": "preset.inputs",
                "message": source_message,
                "code": "required",
                "recoverable": True,
            }
        ],
    )


def _single_allowed_jira_project_key() -> str | None:
    projects = settings.atlassian.jira.jira_allowed_projects
    if not projects:
        return None
    allowed = [project.strip() for project in projects.split(",") if project.strip()]
    if len(allowed) != 1:
        return None
    return allowed[0]


def _effective_inputs_schema(
    *,
    slug: str,
    inputs_schema: list[dict[str, Any]],
    context: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Apply runtime-derived defaults without mutating stored template versions."""

    if slug not in _JIRA_BREAKDOWN_PROJECT_DEFAULT_SLUGS:
        return inputs_schema

    repository = _repository_from_context(context)
    repository_project_key = _jira_project_default_for_repository(repository)
    project_key = repository_project_key or _single_allowed_jira_project_key()
    repository_default = repository if slug in _JIRA_BREAKDOWN_COMPOSITE_SLUGS else None
    effective_schema = [dict(definition) for definition in inputs_schema]
    default_configured_repository = str(
        settings.workflow.github_repository or ""
    ).strip()
    for definition in effective_schema:
        name = definition.get("name")
        if name == _JIRA_BREAKDOWN_PROJECT_INPUT:
            if project_key:
                definition["default"] = project_key
            elif str(definition.get("default") or "").strip() == "TOOL":
                definition["default"] = None
        elif name == "repository" and repository_default:
            definition["default"] = repository_default
        elif name == "repository" and slug in _JIRA_BREAKDOWN_COMPOSITE_SLUGS:
            default_repository = str(definition.get("default") or "").strip()
            if (
                default_repository
                and default_repository == default_configured_repository
            ):
                definition["default"] = None
    return effective_schema


def _repository_from_context(context: Mapping[str, Any] | None) -> str | None:
    if not isinstance(context, Mapping):
        return None
    for key in ("repository", "repo"):
        value = context.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _jira_project_default_for_repository(repository: str | None) -> str | None:
    if not repository:
        return None
    raw = settings.atlassian.jira.jira_project_defaults_by_repository
    if not raw:
        return None
    normalized_repository = repository.strip().lower()
    allowed_projects = {
        project.strip().upper()
        for project in str(settings.atlassian.jira.jira_allowed_projects or "").split(
            ","
        )
        if project.strip()
    }
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate or "=" not in candidate:
            continue
        mapped_repository, mapped_project = candidate.split("=", 1)
        project_key = mapped_project.strip().upper()
        if mapped_repository.strip().lower() != normalized_repository:
            continue
        if allowed_projects and project_key not in allowed_projects:
            raise PresetValidationError(
                f"Configured Jira project default {project_key!r} for repository "
                f"{repository!r} is not in ATLASSIAN_JIRA_ALLOWED_PROJECTS."
            )
        return project_key
    return None


def _jira_project_default_for_context(repository: str | None) -> str | None:
    return (
        _jira_project_default_for_repository(repository)
        or _single_allowed_jira_project_key()
    )


def _is_valid_github_repository(repository: str) -> bool:
    parts = repository.split("/")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
    return (
        len(parts) == 2
        and all(parts)
        and all(all(char in allowed for char in part) for part in parts)
    )


def _render_issue_ref_template(
    template: str,
    issue_value: Mapping[str, Any],
) -> str:
    rendered = str(template or "")
    for key, value in issue_value.items():
        token_value = str(value or "").strip()
        rendered = rendered.replace("{{ " + str(key) + " }}", token_value)
        rendered = rendered.replace("{{" + str(key) + "}}", token_value)
        rendered = rendered.replace("{" + str(key) + "}", token_value)
    return rendered.strip()


def _issue_object_from_ref(
    *,
    provider: str,
    ref_value: str,
    ref_path: Sequence[Any] | None,
) -> dict[str, Any] | None:
    ref = ref_value.strip()
    if not ref:
        return None
    if provider == "github":
        if "#" in ref and not ref.startswith(("http://", "https://")):
            repository, number_text = ref.rsplit("#", 1)
            repository = repository.strip("/")
            if _is_valid_github_repository(repository) and number_text.isdigit():
                return {"repository": repository, "number": int(number_text)}
        parsed = urlparse(ref)
        if parsed.scheme in {"http", "https"} and parsed.netloc.lower() == "github.com":
            parts = [part for part in parsed.path.split("/") if part]
            if (
                len(parts) >= 4
                and parts[2] == "issues"
                and _is_valid_github_repository(f"{parts[0]}/{parts[1]}")
                and parts[3].isdigit()
            ):
                return {
                    "repository": f"{parts[0]}/{parts[1]}",
                    "number": int(parts[3]),
                }
    keys = [
        str(item or "").strip() for item in (ref_path or []) if str(item or "").strip()
    ]
    if keys:
        target: dict[str, Any] = {}
        cursor = target
        for key in keys[:-1]:
            cursor[key] = {}
            cursor = cursor[key]
        cursor[keys[-1]] = ref
        return target
    return None


def _issue_ref_from_mapping(
    issue_value: Mapping[str, Any],
    *,
    provider: str,
    ref_path: Sequence[Any] | None,
) -> str:
    if isinstance(ref_path, Sequence) and not isinstance(
        ref_path, (str, bytes, bytearray)
    ):
        cursor: Any = issue_value
        for path_item in ref_path:
            if not isinstance(cursor, Mapping):
                cursor = None
                break
            cursor = cursor.get(str(path_item or "").strip())
        issue_ref = str(cursor or "").strip()
        if issue_ref:
            return issue_ref

    candidate_keys = (
        ("repository", "number")
        if provider == "github"
        else ("key", "issueKey", "issue_key", "jiraIssueKey")
    )
    if provider == "github":
        repository = str(issue_value.get("repository") or "").strip()
        number = str(issue_value.get("number") or "").strip()
        if repository and number:
            return f"{repository}#{number}"
        for key in ("url", "ref"):
            issue_ref = str(issue_value.get(key) or "").strip()
            if issue_ref:
                return issue_ref
        return ""

    for key in candidate_keys:
        issue_ref = str(issue_value.get(key) or "").strip()
        if issue_ref:
            return issue_ref
    return ""


def _apply_issue_input_overrides(
    *,
    annotations: Mapping[str, Any] | None,
    submitted: dict[str, Any],
) -> dict[str, Any]:
    issue_input = (annotations or {}).get("issueInput")
    if not isinstance(issue_input, Mapping):
        return submitted
    object_input = str(issue_input.get("objectInput") or "").strip()
    ref_input = str(issue_input.get("refInput") or "").strip()
    if not object_input or not ref_input:
        return submitted
    adjusted = dict(submitted)
    provider = str(issue_input.get("provider") or "").strip().lower()
    issue_value = adjusted.get(object_input)
    ref_path_raw = issue_input.get("refPath")
    ref_path = (
        ref_path_raw
        if isinstance(ref_path_raw, Sequence)
        and not isinstance(ref_path_raw, (str, bytes, bytearray))
        else None
    )
    if isinstance(issue_value, Mapping):
        ref_template = str(issue_input.get("refTemplate") or "").strip()
        issue_ref = ""
        if ref_template:
            issue_ref = _render_issue_ref_template(ref_template, issue_value)
        else:
            issue_ref = _issue_ref_from_mapping(
                issue_value,
                provider=provider,
                ref_path=ref_path,
            )
        if issue_ref:
            if not str(adjusted.get(ref_input) or "").strip():
                adjusted[ref_input] = issue_ref
            issue_object = _issue_object_from_ref(
                provider=provider,
                ref_value=issue_ref,
                ref_path=ref_path,
            )
            if issue_object is not None:
                adjusted[object_input] = {**issue_value, **issue_object}
        return adjusted
    if isinstance(issue_value, str):
        issue_ref = issue_value.strip()
        if issue_ref and not str(adjusted.get(ref_input) or "").strip():
            adjusted[ref_input] = issue_ref
        if issue_ref:
            issue_object = _issue_object_from_ref(
                provider=provider,
                ref_value=issue_ref,
                ref_path=ref_path,
            )
            if issue_object is not None:
                adjusted[object_input] = issue_object
        return adjusted
    legacy_ref = str(adjusted.get(ref_input) or "").strip()
    if legacy_ref:
        issue_object = _issue_object_from_ref(
            provider=provider,
            ref_value=legacy_ref,
            ref_path=ref_path,
        )
        if issue_object is not None:
            adjusted[object_input] = issue_object
    return adjusted


def _apply_contextual_input_overrides(
    *,
    slug: str,
    inputs_schema: list[dict[str, Any]],
    submitted: dict[str, Any],
    context: Mapping[str, Any] | None,
    annotations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    adjusted = _apply_issue_input_overrides(
        annotations=annotations,
        submitted=dict(submitted),
    )
    adjusted = _apply_dependent_input_defaults(
        annotations=annotations,
        inputs_schema=inputs_schema,
        submitted=adjusted,
    )

    if slug in {_BATCH_WORKFLOWS_SLUG, _BATCH_GITHUB_WORKFLOWS_SLUG}:
        repository = _repository_from_context(context)
        schema_defaults = _input_schema_defaults_by_name(inputs_schema)
        submitted_repository = str(adjusted.get("repository") or "").strip()
        schema_repository = str(schema_defaults.get("repository", "")).strip()
        if repository and (
            not submitted_repository or submitted_repository == schema_repository
        ):
            adjusted["repository"] = repository
        return adjusted

    if slug not in _JIRA_BREAKDOWN_PROJECT_DEFAULT_SLUGS:
        return adjusted

    repository = _repository_from_context(context)
    repository_project_key = _jira_project_default_for_repository(repository)
    project_key = repository_project_key or _single_allowed_jira_project_key()
    if not repository and not project_key:
        return submitted

    schema_defaults = _input_schema_defaults_by_name(inputs_schema)
    if slug in _JIRA_BREAKDOWN_COMPOSITE_SLUGS:
        submitted_repository = str(adjusted.get("repository") or "").strip()
        schema_repository = schema_defaults.get("repository", "")
        if repository and (
            not submitted_repository or submitted_repository == schema_repository
        ):
            adjusted["repository"] = repository

    if project_key:
        submitted_project = str(
            adjusted.get(_JIRA_BREAKDOWN_PROJECT_INPUT) or ""
        ).strip()
        if (
            not submitted_project
            or submitted_project in _JIRA_BREAKDOWN_REPLACEABLE_PROJECT_DEFAULTS
        ):
            adjusted[_JIRA_BREAKDOWN_PROJECT_INPUT] = project_key
    return adjusted


def _input_schema_defaults_by_name(
    inputs_schema: list[dict[str, Any]],
) -> dict[str, str]:
    return {
        str(definition.get("name") or "")
        .strip(): str(definition.get("default") or "")
        .strip()
        for definition in inputs_schema
        if str(definition.get("name") or "").strip()
    }


def _dependent_default_input_properties(
    annotations: Mapping[str, Any] | None,
    inputs_schema: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Mapping[str, Any]]:
    """Return the field schemas a ``defaultFrom`` rule may reference.

    A preset declares its inputs either as a capability ``inputSchema``
    annotation or as the legacy ``inputs`` list, so both are reduced to the same
    ``{name: field schema}`` view before a rule is validated.
    """

    raw_input_schema = (annotations or {}).get("inputSchema")
    raw_properties = (
        raw_input_schema.get("properties")
        if isinstance(raw_input_schema, Mapping)
        else None
    )
    if isinstance(raw_properties, Mapping) and raw_properties:
        return {
            str(name or "").strip(): field
            for name, field in raw_properties.items()
            if isinstance(field, Mapping)
        }
    properties: dict[str, Mapping[str, Any]] = {}
    for definition in inputs_schema or []:
        if not isinstance(definition, Mapping):
            continue
        name = str(definition.get("name") or "").strip()
        if not name:
            continue
        field_schema = definition.get("schema")
        if isinstance(field_schema, Mapping):
            properties[name] = field_schema
            continue
        options = definition.get("options")
        input_type = str(definition.get("type") or "text").strip().lower()
        if input_type == "enum" and isinstance(options, list):
            properties[name] = {"enum": [str(option) for option in options]}
        elif input_type == "boolean":
            properties[name] = {"type": "boolean"}
        else:
            properties[name] = {"type": "string"}
    return properties


def _dependent_input_default_rules(
    annotations: Mapping[str, Any] | None,
    inputs_schema: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Parse ``uiSchema.<field>.defaultFrom`` rules into ``{field: (source, map)}``.

    A preset uses this when one input's default has to follow another operator
    selection instead of a single static value - for example a batch parent
    whose child publish mode depends on the selected child capability. The rule
    is declarative so the Create page and expansion derive the same default.

    Each rule is validated against the preset input schema so an unresolvable
    reference fails at seed time instead of silently reinstating the static
    default when an operator runs the preset.
    """

    ui_schema = (annotations or {}).get("uiSchema")
    if not isinstance(ui_schema, Mapping):
        return {}
    properties = _dependent_default_input_properties(annotations, inputs_schema)
    rules: dict[str, tuple[str, dict[str, Any]]] = {}
    for raw_name, raw_field_ui in ui_schema.items():
        if not isinstance(raw_field_ui, Mapping):
            continue
        default_from = raw_field_ui.get("defaultFrom")
        if default_from is None:
            continue
        name = str(raw_name or "").strip()
        if not isinstance(default_from, Mapping):
            raise PresetValidationError(
                f"uiSchema.{name}.defaultFrom must be an object."
            )
        source = str(default_from.get("field") or "").strip()
        mapping = default_from.get("map")
        if not source or not isinstance(mapping, Mapping) or not mapping:
            raise PresetValidationError(
                f"uiSchema.{name}.defaultFrom requires a source 'field' and a "
                "non-empty 'map'."
            )
        if _contains_secret_like_value(mapping):
            raise PresetValidationError(
                f"uiSchema.{name}.defaultFrom map contains a secret-like value."
            )
        normalized_map = {
            str(key or "").strip(): value for key, value in mapping.items()
        }
        _validate_dependent_default_references(
            properties=properties,
            name=name,
            source=source,
            mapping=normalized_map,
        )
        rules[name] = (source, normalized_map)
    return rules


def _validate_dependent_default_references(
    *,
    properties: Mapping[str, Any],
    name: str,
    source: str,
    mapping: Mapping[str, Any],
) -> None:
    """Reject a ``defaultFrom`` rule that can never derive its declared value.

    An unknown target or source field, a source value the source field cannot
    hold, or a mapped value the target field would reject all leave the input
    silently falling back to its static default. That is exactly how a typo
    restores the unsafe default this rule exists to replace, so the rule is
    checked against the preset input schema instead of only its own shape.
    """

    target_schema = properties.get(name)
    if not isinstance(target_schema, Mapping):
        raise PresetValidationError(
            f"uiSchema.{name}.defaultFrom targets '{name}', which is not a "
            "preset input."
        )
    source_schema = properties.get(source)
    if not isinstance(source_schema, Mapping):
        raise PresetValidationError(
            f"uiSchema.{name}.defaultFrom reads '{source}', which is not a "
            "preset input."
        )
    source_enum = source_schema.get("enum")
    if isinstance(source_enum, list):
        allowed_sources = {str(option or "").strip() for option in source_enum}
        for key in mapping:
            if key not in allowed_sources:
                raise PresetValidationError(
                    f"uiSchema.{name}.defaultFrom maps '{key}', which is not a "
                    f"'{source}' option."
                )
    for key, value in mapping.items():
        if not _value_matches_input_schema(target_schema, value):
            raise PresetValidationError(
                f"uiSchema.{name}.defaultFrom maps '{key}' to a value "
                f"'{name}' cannot hold."
            )


def _value_matches_input_schema(field_schema: Mapping[str, Any], value: Any) -> bool:
    enum = field_schema.get("enum")
    if isinstance(enum, list):
        return value in enum
    field_type = str(field_schema.get("type") or "").strip().lower()
    if field_type == "boolean":
        return isinstance(value, bool)
    if field_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if field_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field_type == "string":
        return isinstance(value, str)
    if field_type == "array":
        return isinstance(value, list)
    if field_type == "object":
        return isinstance(value, Mapping)
    return value is not None


def _apply_dependent_input_defaults(
    *,
    annotations: Mapping[str, Any] | None,
    inputs_schema: list[dict[str, Any]],
    submitted: dict[str, Any],
) -> dict[str, Any]:
    """Fill omitted inputs from their declared ``defaultFrom`` rule.

    Only an omitted or blank value is derived, so an explicitly submitted value
    - including one the operator changed away from the derived default - always
    wins.
    """

    rules = _dependent_input_default_rules(annotations, inputs_schema)
    if not rules:
        return submitted
    adjusted = dict(submitted)
    schema_defaults = _input_schema_defaults_by_name(inputs_schema)
    for name, (source, mapping) in rules.items():
        if adjusted.get(name) not in (None, ""):
            continue
        source_value = adjusted.get(source)
        if source_value in (None, ""):
            source_value = schema_defaults.get(source)
        mapped = mapping.get(str(source_value or "").strip())
        if mapped is not None:
            adjusted[name] = mapped
    return adjusted


def _nested_schema_defaults(schema: Mapping[str, Any], value: Any) -> Any:
    """Default only missing properties; never activate an omitted optional object."""
    if isinstance(value, dict):
        resolved = deepcopy(value)
        for name, child in (schema.get("properties") or {}).items():
            if not isinstance(child, Mapping):
                continue
            if name not in resolved and "default" in child:
                resolved[name] = deepcopy(child["default"])
            if name in resolved:
                resolved[name] = _nested_schema_defaults(child, resolved[name])
        return resolved
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        return [_nested_schema_defaults(schema["items"], item) for item in value]
    return value


def _contains_secret_like_value(value: Any, *, check_keys: bool = True) -> bool:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if check_keys and _SECRET_LIKE_KEY_PATTERN.search(str(key)):
                return True
            if _contains_secret_like_value(nested, check_keys=check_keys):
                return True
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(
            _contains_secret_like_value(item, check_keys=check_keys) for item in value
        )
    text = str(value or "")
    if _SECRET_LIKE_VALUE_PATTERN.search(text):
        return True
    return any(
        len(parts) == 2 and parts[0].casefold() == "bearer" and bool(parts[1])
        for line in text.splitlines()
        if (parts := line.strip().split())
    )


def _contains_secret_like_default(value: Any, schema: Mapping[str, Any]) -> bool:
    """Native contracts validate names; all values still receive secret checks."""
    if not isinstance(schema, Mapping):
        schema = {}
    contract = schema.get("x-moonmind-input-contract")
    if contract is not None and value is not None:
        return contains_unsafe_capability_default(value, schema)
    if isinstance(value, Mapping):
        properties = schema.get("properties") or {}
        return any(
            _SECRET_LIKE_KEY_PATTERN.search(str(key))
            or _contains_secret_like_default(nested, properties.get(key) or {})
            for key, nested in value.items()
        )
    return _contains_secret_like_value(value)


def _capability_contract_from_inputs(
    *,
    inputs_schema: list[dict[str, Any]],
    annotations: Mapping[str, Any] | None,
    slug: str,
    title: str,
    description: str | None,
    preset_digest: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    parts = capability_contract_from_legacy_inputs(
        inputs_schema=inputs_schema,
        annotations=annotations,
    )
    contract = normalize_capability_input_contract(
        owner=CapabilityInputOwner(
            id=slug,
            kind="preset",
            label=title,
            description=description,
            content_digest=preset_digest,
        ),
        parts=parts,
    )
    return contract["inputSchema"], contract["uiSchema"], contract["defaults"]


def _schema_contract_input_definitions(
    *,
    input_schema: Mapping[str, Any],
    ui_schema: Mapping[str, Any],
    defaults: Mapping[str, Any],
) -> list[dict[str, Any]]:
    properties = input_schema.get("properties")
    if not isinstance(properties, Mapping):
        return []
    required = {
        str(item or "").strip()
        for item in input_schema.get("required") or []
        if str(item or "").strip()
    }
    definitions: list[dict[str, Any]] = []
    for name, raw_field_schema in properties.items():
        field_name = str(name or "").strip()
        field_schema = (
            dict(raw_field_schema) if isinstance(raw_field_schema, Mapping) else {}
        )
        if not field_name:
            continue
        field_type = str(field_schema.get("type") or "text").strip().lower()
        if field_type == "boolean":
            input_type = "boolean"
        elif isinstance(field_schema.get("enum"), list):
            input_type = "enum"
        else:
            input_type = "text"
        definitions.append(
            {
                "name": field_name,
                "label": str(field_schema.get("title") or field_name).strip(),
                "type": input_type,
                "required": field_name in required,
                **({"default": defaults[field_name]} if field_name in defaults else {}),
                **(
                    {"options": [str(item) for item in field_schema.get("enum") or []]}
                    if input_type == "enum"
                    else {}
                ),
                "schema": field_schema,
                **(
                    {"uiSchema": dict(ui_schema[field_name])}
                    if isinstance(ui_schema.get(field_name), Mapping)
                    else {}
                ),
            }
        )
    return definitions


def _normalize_seed_annotations(item: Mapping[str, Any]) -> dict[str, Any]:
    annotations = dict(item.get("annotations") or {})
    for source_key, target_key in (
        ("inputSchema", "inputSchema"),
        ("input_schema", "inputSchema"),
        ("uiSchema", "uiSchema"),
        ("ui_schema", "uiSchema"),
        ("defaults", "defaults"),
        ("checkpointBranching", "checkpointBranching"),
        ("checkpoint_branching", "checkpointBranching"),
    ):
        value = item.get(source_key)
        if isinstance(value, Mapping):
            annotations[target_key] = dict(value)
    raw_inputs = item.get("inputs")
    return _normalize_preset_annotations(
        annotations,
        raw_inputs if isinstance(raw_inputs, list) else None,
    )


def _effective_template_inputs(
    template: Preset, context: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """Apply the same typed input contract at root and nested preset boundaries."""
    schema = _effective_inputs_schema(
        slug=template.slug,
        inputs_schema=template.inputs_schema or [],
        context=context,
    )
    annotations = template.annotations or {}
    annotated = annotations.get("inputSchema")
    if not isinstance(annotated, Mapping):
        return schema
    definitions = _schema_contract_input_definitions(
        input_schema=annotated,
        ui_schema=(
            annotations.get("uiSchema")
            if isinstance(annotations.get("uiSchema"), Mapping)
            else {}
        ),
        defaults=(
            annotations.get("defaults")
            if isinstance(annotations.get("defaults"), Mapping)
            else {}
        ),
    )
    names = {str(field.get("name") or "").strip() for field in schema}
    return [*schema, *(field for field in definitions if field["name"] not in names)]


def _normalize_preset_annotations(
    annotations: Mapping[str, Any] | None,
    inputs_schema: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    normalized = dict(annotations or {})
    if _contains_secret_like_default(
        normalized.get("defaults"), normalized.get("inputSchema") or {}
    ):
        raise PresetValidationError(
            "Capability schema defaults contain a secret-like value."
        )
    checkpoint_branching_alias = normalized.pop("checkpoint_branching", None)
    if (
        checkpoint_branching_alias is not None
        and "checkpointBranching" not in normalized
    ):
        normalized["checkpointBranching"] = checkpoint_branching_alias
    checkpoint_branching = normalized.get("checkpointBranching")
    if checkpoint_branching is not None:
        normalized["checkpointBranching"] = _normalize_checkpoint_branching_policy(
            checkpoint_branching
        )
    # Reject a malformed or unresolvable dependent-default rule at seed time
    # rather than letting an input silently fall back to its static default at
    # expansion.
    _dependent_input_default_rules(normalized, inputs_schema)
    # MoonLadderStudios/MoonMind#4099: fail fast on a malformed opt-in
    # title-enrichment declaration at seed time.
    _normalize_title_enrichment_policy(
        normalized.get("titleEnrichment") or normalized.get("title_enrichment")
    )
    return normalized


def _normalize_checkpoint_branching_policy(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise PresetValidationError(
            "Template checkpointBranching annotation must be an object."
        )

    enabled = value.get("enabled", False)
    if enabled is False:
        return {"enabled": False}
    if enabled is not True:
        raise PresetValidationError(
            "checkpointBranching.enabled must be true or false."
        )

    triggers = _normalize_checkpoint_branching_triggers(value.get("triggers"))
    max_branches = _positive_int_field(
        value.get("maxBranchesPerCheckpoint"),
        field_name="maxBranchesPerCheckpoint",
    )
    max_turns = _positive_int_field(
        value.get("maxTurnsPerBranch"),
        field_name="maxTurnsPerBranch",
    )

    promotion_policy = str(value.get("promotionPolicy") or "").strip()
    if promotion_policy != "approval_gated":
        raise PresetValidationError(
            "checkpointBranching.promotionPolicy must be 'approval_gated'."
        )

    workspace_policy = str(value.get("defaultWorkspacePolicy") or "").strip()
    if workspace_policy not in _CHECKPOINT_BRANCHING_WORKSPACE_POLICIES:
        supported = ", ".join(sorted(_CHECKPOINT_BRANCHING_WORKSPACE_POLICIES))
        raise PresetValidationError(
            "checkpointBranching.defaultWorkspacePolicy must be one of: "
            f"{supported}."
        )

    runtime_context_policy = str(
        value.get("runtimeContextPolicy") or "fresh_agent_run"
    ).strip()
    if runtime_context_policy not in _CHECKPOINT_BRANCHING_RUNTIME_CONTEXT_POLICIES:
        supported = ", ".join(sorted(_CHECKPOINT_BRANCHING_RUNTIME_CONTEXT_POLICIES))
        raise PresetValidationError(
            "checkpointBranching.runtimeContextPolicy must be one of: " f"{supported}."
        )

    publish_mode = str(value.get("publishMode") or "none").strip()
    if publish_mode != "none":
        raise PresetValidationError(
            "checkpointBranching.publishMode must be 'none'; promotion remains "
            "approval-gated."
        )

    side_effect_policy = str(value.get("sideEffectPolicy") or "isolated").strip()
    if side_effect_policy not in _CHECKPOINT_BRANCHING_SIDE_EFFECT_POLICIES:
        supported = ", ".join(sorted(_CHECKPOINT_BRANCHING_SIDE_EFFECT_POLICIES))
        raise PresetValidationError(
            "checkpointBranching.sideEffectPolicy must be one of: " f"{supported}."
        )

    budget = value.get("maxBudgetUsd")
    if budget is not None:
        try:
            budget_value = float(budget)
        except (TypeError, ValueError) as exc:
            raise PresetValidationError(
                "checkpointBranching.maxBudgetUsd must be a positive number."
            ) from exc
        if not math.isfinite(budget_value):
            raise PresetValidationError(
                "checkpointBranching.maxBudgetUsd must be a finite number."
            )
        if budget_value <= 0:
            raise PresetValidationError(
                "checkpointBranching.maxBudgetUsd must be greater than zero."
            )
    else:
        budget_value = None

    requested_work_branch = str(value.get("gitWorkBranch") or "").strip()
    if requested_work_branch and _is_protected_branch_ref(requested_work_branch):
        raise PresetValidationError(
            "checkpointBranching.gitWorkBranch must not target a protected branch."
        )
    if requested_work_branch:
        try:
            _validate_work_branch(
                requested_work_branch,
                product_branch_id="checkpoint-branching-preset-policy",
            )
        except CheckpointBranchGitBindingError as exc:
            raise PresetValidationError(
                "checkpointBranching.gitWorkBranch must be a sanitized, "
                "non-protected branch ref."
            ) from exc

    branch_templates = _normalize_checkpoint_branch_templates(
        value.get("branchTemplates")
    )
    normalized: dict[str, Any] = {
        "enabled": True,
        "triggers": triggers,
        "maxBranchesPerCheckpoint": max_branches,
        "maxTurnsPerBranch": max_turns,
        "promotionPolicy": promotion_policy,
        "defaultWorkspacePolicy": workspace_policy,
        "runtimeContextPolicy": runtime_context_policy,
        "publishMode": "none",
        "sideEffectPolicy": side_effect_policy,
        "branchTemplates": branch_templates,
    }
    if budget_value is not None:
        normalized["maxBudgetUsd"] = budget_value
    if requested_work_branch:
        normalized["gitWorkBranch"] = requested_work_branch
    return normalized


def _normalize_title_enrichment_policy(value: Any) -> dict[str, Any] | None:
    """Normalize the opt-in issue-search title-enrichment declaration.

    MoonLadderStudios/MoonMind#4099: a small pinned-preset annotation that
    connects the accepted typed resolver result to the workflow-owned shared
    title transition. Absent/false-enabled means no automatic enrichment.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise PresetValidationError(
            "Template titleEnrichment annotation must be an object."
        )
    enabled = value.get("enabled", value.get("enable", False))
    if enabled is False or enabled is None:
        return None
    if enabled is not True:
        raise PresetValidationError("titleEnrichment.enabled must be true or false.")
    provider = str(value.get("provider") or "").strip().lower()
    if provider not in ("github",):
        raise PresetValidationError("titleEnrichment.provider must be 'github'.")
    source_tool = str(value.get("sourceTool") or value.get("source_tool") or "").strip()
    if not source_tool:
        raise PresetValidationError(
            "titleEnrichment.sourceTool is required when enabled."
        )
    target_style = str(
        value.get("targetStyle") or value.get("target_style") or "base-colon-hash"
    ).strip()
    if target_style != "base-colon-hash":
        raise PresetValidationError(
            "titleEnrichment.targetStyle must be 'base-colon-hash'."
        )
    return {
        "enabled": True,
        "provider": provider,
        "sourceTool": source_tool,
        "targetStyle": target_style,
    }


def _normalize_checkpoint_branching_triggers(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PresetValidationError(
            "checkpointBranching.triggers must be a non-empty list."
        )
    triggers: list[str] = []
    for raw_trigger in value:
        trigger = str(raw_trigger or "").strip()
        if not trigger:
            continue
        if trigger not in _CHECKPOINT_BRANCHING_SUPPORTED_TRIGGERS:
            supported = ", ".join(sorted(_CHECKPOINT_BRANCHING_SUPPORTED_TRIGGERS))
            raise PresetValidationError(
                f"Unsupported checkpointBranching trigger '{trigger}'. "
                f"Supported: {supported}."
            )
        if trigger not in triggers:
            triggers.append(trigger)
    if not triggers:
        raise PresetValidationError(
            "checkpointBranching.triggers must include at least one configured trigger."
        )
    return triggers


def _positive_int_field(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise PresetValidationError(
            f"checkpointBranching.{field_name} must be positive."
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise PresetValidationError(
            f"checkpointBranching.{field_name} must be positive."
        ) from exc
    if parsed <= 0:
        raise PresetValidationError(
            f"checkpointBranching.{field_name} must be greater than zero."
        )
    return parsed


def _normalize_checkpoint_branch_templates(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PresetValidationError(
            "checkpointBranching.branchTemplates must be a non-empty list."
        )
    templates: list[dict[str, str]] = []
    labels: set[str] = set()
    for index, raw_template in enumerate(value, start=1):
        if not isinstance(raw_template, Mapping):
            raise PresetValidationError(
                f"checkpointBranching.branchTemplates[{index}] must be an object."
            )
        label = str(raw_template.get("label") or "").strip()
        instructions_ref = str(raw_template.get("instructionsRef") or "").strip()
        if not label or not instructions_ref:
            raise PresetValidationError(
                "checkpointBranching.branchTemplates require label and instructionsRef."
            )
        if label in labels:
            raise PresetValidationError(
                f"Duplicate checkpointBranching branch template label '{label}'."
            )
        labels.add(label)
        templates.append({"label": label, "instructionsRef": instructions_ref})
    if not templates:
        raise PresetValidationError(
            "checkpointBranching.branchTemplates must include at least one template."
        )
    return templates


def _is_protected_branch_ref(ref: str) -> bool:
    normalized = ref.removeprefix("refs/heads/").lower()
    return normalized in {
        "main",
        "master",
        "trunk",
        "develop",
    } or normalized.startswith("release/")


def _serialize_template(
    *,
    template: Preset,
    is_favorite: bool,
    recent_applied_at: datetime | None,
    include_detail: bool,
) -> dict[str, Any]:
    preset_digest = _preset_digest(template)
    input_schema, ui_schema, defaults = _capability_contract_from_inputs(
        inputs_schema=template.inputs_schema or [],
        annotations=template.annotations or {},
        slug=template.slug,
        title=template.title,
        description=template.description,
        preset_digest=preset_digest,
    )
    serialized = {
        "slug": template.slug,
        "title": template.title,
        "description": template.description,
        "tags": list(template.tags or []),
        "inputs": _effective_inputs_schema(
            slug=template.slug,
            inputs_schema=template.inputs_schema or [],
        ),
        "inputSchema": input_schema,
        "uiSchema": ui_schema,
        "defaults": defaults,
        "requiredCapabilities": _normalize_capabilities(
            list(template.required_capabilities or [])
        ),
        "releaseStatus": template.release_status.value,
        "presetDigest": preset_digest,
        "isFavorite": is_favorite,
        "recentAppliedAt": (
            recent_applied_at.astimezone(UTC).isoformat() if recent_applied_at else None
        ),
    }
    # The declared workflow publication is the preset's contract, so authoring
    # can show it on selection instead of guessing from the slug.
    workflow_publish = (template.annotations or {}).get("workflowPublish")
    if isinstance(workflow_publish, dict) and workflow_publish:
        serialized["workflowPublish"] = dict(workflow_publish)
    if include_detail:
        serialized.update(
            {
                "steps": list(template.steps or []),
                "annotations": dict(template.annotations or {}),
                "reviewedBy": (
                    str(template.reviewed_by) if template.reviewed_by else None
                ),
                "reviewedAt": (
                    template.reviewed_at.isoformat() if template.reviewed_at else None
                ),
            }
        )
    return serialized


def load_seed_template_definitions(seed_dir: Path) -> list[dict[str, Any]]:
    """Load seed template definitions from YAML files."""

    if not seed_dir.exists():
        return []
    loaded: list[dict[str, Any]] = []
    for yaml_path in sorted(seed_dir.glob("*.yaml")):
        document = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        if not isinstance(document, dict):
            continue
        schema = (document.get("annotations") or {}).get("inputSchema", {})
        system = schema.get("properties", {}).get("system_inputs", {})
        if pack_id := system.pop("x-framework-inputs", None):
            from moonmind.security.framework_registry import framework_input_schema

            schema["properties"]["system_inputs"] = {
                **framework_input_schema(pack_id),
                **system,
            }
        document["seedSource"] = str(yaml_path)
        loaded.append(document)
    return loaded


def _is_deployment_seed(template: Preset) -> bool:
    # Account-free operator presets also have no creator. Only recorded seed
    # provenance permits refresh; a matching slug cannot establish ownership.
    return template.created_by is None and bool(str(template.seed_source or "").strip())


@dataclass(slots=True)
class SeedSyncResult:
    """Summary of a seed synchronization run."""

    created: int = 0
    updated: int = 0


def _validate_moonspec_remediation_topology(steps: list[dict[str, Any]]) -> None:
    """Validate either the canonical loop or a replay-only static topology."""

    loop_specs: list[Mapping[str, Any]] = []
    for step in steps:
        annotations = step.get("annotations")
        if not isinstance(annotations, Mapping):
            continue
        raw_loop = annotations.get("remediationLoop")
        if isinstance(raw_loop, Mapping):
            loop_specs.append(raw_loop)
    if loop_specs:
        if len(loop_specs) != 1:
            raise PresetValidationError(
                "A resolved plan may declare only one remediation loop."
            )
        try:
            loop_spec = RemediationLoopSpec.model_validate(loop_specs[0])
            validate_remediation_loop_agent_instructions(loop_spec)
        except ValueError as exc:
            raise PresetValidationError(
                f"Invalid remediation loop contract: {exc}"
            ) from exc
        if any(
            isinstance(step.get("annotations"), Mapping)
            and (
                step["annotations"].get("moonSpecRemediationAttempt") is not None
                or step["annotations"].get("moonSpecRemediationMaxAttempts") is not None
            )
            for step in steps
        ):
            raise PresetValidationError(
                "A remediation loop cannot be mixed with pre-expanded attempts."
            )
        return

    chain: list[tuple[int, str, int, int, bool]] = []
    for index, step in enumerate(steps):
        annotations = step.get("annotations")
        if not isinstance(annotations, Mapping):
            continue
        role = (
            str(
                annotations.get("issueImplementRole")
                or annotations.get("jiraOrchestrateRole")
                or ""
            )
            .strip()
            .lower()
        )
        if role not in {"moonspec-remediation", "moonspec-verification-gate"}:
            continue
        try:
            attempt = int(annotations.get("moonSpecRemediationAttempt"))
            maximum = int(annotations.get("moonSpecRemediationMaxAttempts"))
        except (TypeError, ValueError) as exc:
            raise PresetValidationError(
                "MoonSpec remediation annotations require integer attempt metadata."
            ) from exc
        chain.append(
            (
                index,
                role,
                attempt,
                maximum,
                annotations.get("moonSpecFinalRemediationGate") is True,
            )
        )
    if not chain:
        return
    maxima = {item[3] for item in chain}
    if len(maxima) != 1:
        raise PresetValidationError(
            "MoonSpec remediation nodes must declare one shared maximum attempt count."
        )
    maximum = next(iter(maxima))
    if maximum < 1:
        raise PresetValidationError("MoonSpec remediation maximum must be positive.")
    active = [item for item in chain if item[2] <= maximum]
    expected_count = maximum * 2
    if len(active) != expected_count:
        raise PresetValidationError(
            "remediation_max_attempts must activate a complete, unambiguous "
            "remediation and verification topology."
        )
    chain_indices = [item[0] for item in active]
    if chain_indices != list(
        range(chain_indices[0], chain_indices[0] + expected_count)
    ):
        raise PresetValidationError(
            "No publication or unrelated node may appear inside the MoonSpec "
            "remediation chain."
        )
    for attempt in range(1, maximum + 1):
        pair = sorted(
            (item for item in active if item[2] == attempt),
            key=lambda item: item[0],
        )
        if (
            len(pair) != 2
            or pair[0][1] != "moonspec-remediation"
            or pair[1][1] != "moonspec-verification-gate"
            or pair[1][0] != pair[0][0] + 1
        ):
            raise PresetValidationError(
                f"MoonSpec remediation attempt {attempt} must be one adjacent "
                "remediation/verifier pair."
            )
        if pair[1][4] != (attempt == maximum):
            raise PresetValidationError(
                "Only the active final MoonSpec verifier may be marked as the final gate."
            )


class PresetCatalogService:
    """Catalog service for presets."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._template_env = SandboxedEnvironment(
            autoescape=False,
            undefined=StrictUndefined,
        )
        # Rendered shell commands pass operator values as one literal word.
        self._template_env.filters["shell_quote"] = lambda value: shlex.quote(
            "" if value is None else str(value)
        )

    async def check_saved_capabilities(
        self, request: SavedPresetCapabilitiesInput
    ) -> dict[str, Any]:
        """Check saved requirements without granting capabilities or editing steps."""
        admitted = set(_normalize_capabilities(request.required_capabilities))
        gaps: list[dict[str, Any]] = []
        for saved in request.presets:
            slug = saved["slug"]
            if request.principal is not None:
                # Only the retained pre-instance Activity wire shape includes
                # principal. It identifies historical provenance, not authority.
                template = await self._legacy_readiness_template(
                    saved, request.principal
                )
                if template is None:
                    gaps.append(
                        {"slug": slug, "reason": "legacy_preset_requires_refresh"}
                    )
                    continue
            else:
                if (
                    saved.get("scope")
                    or saved.get("scopeRef")
                    or saved.get("scope_ref")
                ):
                    gaps.append(
                        {"slug": slug, "reason": "legacy_preset_requires_refresh"}
                    )
                    continue
                try:
                    template = await self._get_instance_template(
                        slug=_normalize_slug(slug)
                    )
                except PresetNotFoundError:
                    retained = await self._session.scalar(
                        select(Preset.id)
                        .where(
                            Preset.slug == _normalize_slug(slug),
                            Preset.scope_type.is_not(None),
                            Preset.is_active.is_(True),
                        )
                        .limit(1)
                    )
                    gaps.append(
                        {
                            "slug": slug,
                            "reason": (
                                "preset_catalog_conversion_required"
                                if retained is not None
                                else "preset_unavailable"
                            ),
                        }
                    )
                    continue
            try:
                required = await self._current_declared_capabilities(
                    template,
                    path=[_template_path_label(slug=template.slug)],
                    visited={template.slug},
                )
            except PresetValidationError as exc:
                gaps.append(
                    {
                        "slug": slug,
                        "reason": "preset_composition_unavailable",
                        "errors": exc.errors,
                    }
                )
                continue
            missing = sorted(set(required) - admitted)
            if missing:
                gaps.append({"slug": slug, "missingCapabilities": missing})
        if not gaps:
            return {"status": "ready"}
        missing = sorted(
            {cap for gap in gaps for cap in gap.get("missingCapabilities", [])}
        )
        conversion_required = any(
            gap.get("reason") == "preset_catalog_conversion_required" for gap in gaps
        )
        detail = ", ".join(missing) if missing else "an available preset definition"
        return {
            "status": "refresh_required",
            "code": "saved_preset_capabilities_stale",
            "definitionId": request.definition_id,
            "missingCapabilities": missing,
            "presets": gaps,
            "message": (
                "Saved schedule is blocked because its preset catalog requires "
                "guarded single-user conversion. Inspect singleUserConversion in "
                "/healthz and the API startup logs, resolve the reported conversion "
                "blocker, then restart the API to complete conversion and seed "
                "synchronization. The saved schedule and its admitted requirements "
                "are preserved; readiness will be checked again on its next launch."
                if conversion_required
                else (
                    f"Saved schedule requires a plan refresh: missing {detail}. "
                    "In Workflow Create, reapply the listed presets and save a replacement "
                    "schedule with the same repository, runtime, model, effort, and cadence; "
                    "then retire the old schedule. Review the newly required capabilities "
                    "before admission. Restarting workers does not refresh saved requirements."
                )
            ),
        }

    async def _legacy_readiness_template(
        self, saved: Mapping[str, str], principal: str
    ) -> Preset | None:
        """Resolve a recorded Activity identity through committed conversion proof.

        Never infer identity from the surviving slug or a generated suffix. A
        collision, deletion or newly authored replacement cannot substitute for
        the original preset. No user lookup or personal runtime ownership occurs.
        """
        from api_service.services.single_user_conversion import (
            SCHEMA_REVISION,
            SingleUserConversionRun,
            _is_production_completion,
        )

        scope = saved.get("scope", "global")
        scope_ref = saved.get("scopeRef") or None
        if scope not in {"global", "personal"} or saved.get("scope_ref"):
            return None
        if scope == "personal":
            scope_ref = scope_ref or principal
            if scope_ref != principal:
                return None
        elif scope_ref is not None:
            return None
        slug = _normalize_slug(saved["slug"])
        identities: set[UUID] = set()
        receipts = await self._session.scalars(
            select(SingleUserConversionRun).where(
                SingleUserConversionRun.status == "complete"
            )
        )
        for receipt in receipts:
            proof = receipt.result_json
            if not isinstance(proof, dict):
                continue
            revision = proof.get("schema_revision")
            if not isinstance(revision, str):
                continue
            if revision not in {
                "397_instance_preset_catalog",
                SCHEMA_REVISION,
            } or not _is_production_completion(
                proof,
                schema_revision=revision,
                required_transforms=("artifacts", "profile_secrets", "presets"),
            ):
                continue
            entries = proof["transforms"]["presets"].get("legacy_identities")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or (
                    entry.get("scope"),
                    entry.get("scopeRef"),
                    entry.get("slug"),
                ) != (scope, scope_ref, slug):
                    continue
                if not {"scope", "scopeRef", "slug", "presetId"}.issubset(entry):
                    return None
                try:
                    identities.add(UUID(entry["presetId"]))
                except (ValueError, TypeError, KeyError, AttributeError):
                    return None
        if len(identities) != 1:
            return None
        return await self._session.scalar(
            select(Preset).where(
                Preset.id == next(iter(identities)),
                Preset.scope_type.is_(None),
                Preset.is_active.is_(True),
            )
        )

    async def _get_instance_template(
        self,
        *,
        slug: str,
        include_inactive: bool = False,
    ) -> Preset:
        stmt = (
            select(Preset)
            .where(
                Preset.slug == slug,
                Preset.scope_type.is_(None),
            )
            .limit(1)
        )
        if not include_inactive:
            stmt = stmt.where(Preset.is_active.is_(True))
        result = await self._session.execute(stmt)
        template = result.scalar_one_or_none()
        if template is None:
            raise PresetNotFoundError("Template not found.")
        return template

    async def list_templates(
        self,
        *,
        tag: str | None = None,
        search: str | None = None,
        favorites_only: bool = False,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        stmt = select(Preset).where(Preset.scope_type.is_(None))
        if not include_inactive:
            stmt = stmt.where(Preset.is_active.is_(True))

        template_rows = (await self._session.execute(stmt)).scalars().all()
        lowered_tag = str(tag or "").strip().lower()
        lowered_search = str(search or "").strip().lower()

        favorites_map: dict[UUID, bool] = {}
        recents_map: dict[UUID, datetime] = {}
        favorite_rows = (
            (
                await self._session.execute(
                    select(PresetFavorite.template_id).where(
                        PresetFavorite.user_id.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        favorites_map = {template_id: True for template_id in favorite_rows}

        recent_rows = (
            await self._session.execute(
                select(
                    PresetRecent.template_id,
                    PresetRecent.applied_at,
                )
                .where(PresetRecent.user_id.is_(None))
                .order_by(PresetRecent.applied_at.desc())
            )
        ).all()
        for template_id, applied_at in recent_rows:
            if template_id not in recents_map:
                recents_map[template_id] = applied_at

        serialized: list[dict[str, Any]] = []
        for template in template_rows:
            if lowered_tag and lowered_tag not in {
                str(item).lower() for item in template.tags or []
            }:
                continue
            if lowered_search:
                haystack = " ".join(
                    [
                        template.slug,
                        template.title,
                        template.description,
                        " ".join(str(item) for item in (template.tags or [])),
                    ]
                ).lower()
                if lowered_search not in haystack:
                    continue
            is_favorite = bool(favorites_map.get(template.id, False))
            if favorites_only and not is_favorite:
                continue
            serialized.append(
                _serialize_template(
                    template=template,
                    is_favorite=is_favorite,
                    recent_applied_at=recents_map.get(template.id),
                    include_detail=False,
                )
            )
        serialized.sort(
            key=lambda item: (
                not item["isFavorite"],
                item["recentAppliedAt"] is None,
                (
                    -datetime.fromisoformat(item["recentAppliedAt"]).timestamp()
                    if item["recentAppliedAt"]
                    else 0
                ),
                item["title"].lower(),
            )
        )
        logger.info(
            "preset_catalog.list",
            extra={
                "favorites_only": favorites_only,
                "results": len(serialized),
            },
        )
        return serialized

    async def get_template(
        self,
        *,
        slug: str,
    ) -> dict[str, Any]:

        template = await self._get_instance_template(
            slug=_normalize_slug(slug),
        )
        is_favorite = False
        recent_applied_at = None
        favorite = await self._session.execute(
            select(PresetFavorite.id).where(
                PresetFavorite.user_id.is_(None),
                PresetFavorite.template_id == template.id,
            )
        )
        is_favorite = favorite.scalar_one_or_none() is not None
        recent = await self._session.execute(
            select(PresetRecent.applied_at)
            .where(
                PresetRecent.user_id.is_(None),
                PresetRecent.template_id == template.id,
            )
            .order_by(PresetRecent.applied_at.desc())
            .limit(1)
        )
        recent_applied_at = recent.scalar_one_or_none()

        return _serialize_template(
            template=template,
            is_favorite=is_favorite,
            recent_applied_at=recent_applied_at,
            include_detail=True,
        )

    async def create_template(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        tags: list[Any] | None,
        inputs_schema: list[dict[str, Any]],
        steps: list[dict[str, Any]],
        annotations: dict[str, Any] | None = None,
        required_capabilities: list[Any] | None = None,
        release_status: PresetReleaseStatus = PresetReleaseStatus.DRAFT,
        seed_source: str | None = None,
        auto_commit: bool = True,
    ) -> dict[str, Any]:
        template = await self._new_template(
            slug=slug,
            title=title,
            description=description,
            tags=tags,
            inputs_schema=inputs_schema,
            steps=steps,
            annotations=annotations,
            required_capabilities=required_capabilities,
            release_status=release_status,
            seed_source=seed_source,
        )
        errors = await self._definition_reference_errors(
            {template.slug: template}, candidates={template.slug: template}
        )
        if errors[template.slug]:
            raise _definition_validation_error(errors[template.slug])
        await self._add_template(template, auto_commit=auto_commit)
        return _serialize_template(
            template=template,
            is_favorite=False,
            recent_applied_at=None,
            include_detail=True,
        )

    async def _new_template(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        tags: list[Any] | None,
        inputs_schema: list[dict[str, Any]],
        steps: list[dict[str, Any]],
        annotations: dict[str, Any] | None,
        required_capabilities: list[Any] | None,
        release_status: PresetReleaseStatus,
        seed_source: str | None,
    ) -> Preset:
        """Build a structurally valid, unsaved definition for a new slug."""
        normalized_slug = _normalize_slug(slug)
        existing = await self._session.execute(
            select(Preset.id).where(
                Preset.slug == normalized_slug,
                Preset.scope_type.is_(None),
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise PresetConflictError("Template slug already exists in this instance.")

        normalized_title = str(title or "").strip()
        normalized_description = str(description or "").strip()
        if not normalized_title:
            raise PresetValidationError("title is required")
        if not normalized_description:
            raise PresetValidationError("description is required")

        validated_inputs = self._validate_inputs_schema(inputs_schema)
        try:
            validate_model_selection_authoring(steps, field_name="steps")
        except RuntimeIntentValidationError as exc:
            raise PresetValidationError(str(exc)) from exc
        validated_steps = self._validate_template_steps(steps)
        derived_capabilities = _normalize_capabilities(
            (required_capabilities or [])
            + [
                cap
                for step in validated_steps
                for cap in _extract_step_capabilities(step)
            ]
        )
        return Preset(
            id=uuid4(),
            slug=normalized_slug,
            scope_type=None,
            title=normalized_title,
            description=normalized_description,
            tags=_normalize_tag_list(tags),
            required_capabilities=derived_capabilities,
            inputs_schema=validated_inputs,
            steps=validated_steps,
            annotations=_normalize_preset_annotations(annotations, validated_inputs),
            max_step_count=_template_max_step_count(validated_steps),
            release_status=release_status,
            seed_source=seed_source,
            is_active=True,
        )

    async def _add_template(self, template: Preset, *, auto_commit: bool) -> None:
        try:
            async with self._session.begin_nested():
                self._session.add(template)
                await self._session.flush()
        except IntegrityError as exc:
            if getattr(
                exc.orig, "sqlstate", None
            ) == "23505" or "UNIQUE constraint failed" in str(exc.orig):
                raise PresetConflictError(
                    "Template slug already exists in this instance."
                ) from exc
            raise
        if auto_commit:
            await self._session.commit()
            await self._session.refresh(template)
            logger.info(
                "preset_catalog.create",
                extra={
                    "slug": template.slug,
                },
            )

    async def _unresolvable_skills(self, names: set[str]) -> dict[str, str | None]:
        """Return the named Skills product admission cannot resolve.

        Admission resolves selected Skills and their required Skills from
        built-in and deployment sources only (no repository is checked out
        yet), so authoring runs the same resolver, without consulting worker
        or provider readiness. A missing Skill maps to ``None``; a present
        Skill whose requirements fail maps to the resolver's reason.
        """
        from moonmind.schemas.agent_skill_models import (
            SkillSelector,
            SkillSelectorEntry,
        )
        from moonmind.services.skill_resolution import (
            AgentSkillResolver,
            SkillResolutionContext,
        )

        resolver = AgentSkillResolver()
        context = SkillResolutionContext(
            snapshot_id="preset-authoring", db_session=self._session
        )

        def selector(selected: list[str]) -> SkillSelector:
            return SkillSelector(
                include=[SkillSelectorEntry(name=name) for name in selected]
            )

        # A versioned selector is refused by admission, so it never resolves.
        selectable = sorted(name for name in names if ":" not in name)
        available = (
            {
                entry.skill_name.lower()
                for entry in await resolver.query_catalog(selector(selectable), context)
            }
            if selectable
            else set()
        )
        unresolvable: dict[str, str | None] = {
            name: None for name in names if name not in available
        }
        present = [name for name in selectable if name in available]
        if present:
            try:
                await resolver.resolve(selector(present), context)
            except ValueError:
                # Resolve each Skill alone to attribute the failure.
                for name in present:
                    try:
                        await resolver.resolve(selector([name]), context)
                    except ValueError as exc:
                        unresolvable[name] = str(exc)
        return unresolvable

    async def _definition_reference_errors(
        self,
        definitions: Mapping[str, Preset],
        *,
        candidates: Mapping[str, Preset],
    ) -> dict[str, list[dict[str, Any]]]:
        """Resolve each definition's named Skills, Tools, and composition.

        ``candidates`` are definitions being created or changed together;
        includes resolve to them before the stored catalog, so a batch may
        reference its own members in any order. Every included definition's
        Skills and Tools are checked too: a failure there addresses the
        editable root include field, and ``includePath`` keeps the nested
        ancestry. Statically disabled steps, templated names, and security
        plan runs resolve during expansion.
        """
        # (definition slug, root step index, error path, include path,
        # step index, name, is_skill)
        references: list[tuple[str, int, str, list[str] | None, int, str, bool]] = []
        # Errors keyed by their root step index, so each definition reports
        # in step order.
        found: dict[str, list[tuple[int, dict[str, Any]]]] = {
            slug: [] for slug in definitions
        }
        for slug, definition in definitions.items():
            references.extend(
                (
                    slug,
                    index,
                    f"steps[{index - 1}].{field}",
                    None,
                    index,
                    name,
                    is_skill,
                )
                for index, field, name, is_skill in _step_references(definition)
            )
            root_path = [_template_path_label(slug=slug)]
            for index, step in enumerate(definition.steps or [], start=1):
                if not _preset_step_enabled(step.get("enabled", True)):
                    continue
                include, field = _declared_include(step, index=index)
                if include is None:
                    continue
                error_path = f"steps[{index - 1}].{field}"
                try:
                    child, _alias, child_path = await self._resolve_include_target(
                        include, path=root_path, visited={slug}, candidates=candidates
                    )
                    reached = [
                        (child, child_path),
                        *await self._declared_descendants(
                            child,
                            path=child_path,
                            visited={slug, child.slug},
                            candidates=candidates,
                        ),
                    ]
                except PresetValidationError as exc:
                    found[slug].extend(
                        (index, {**error, "path": error_path})
                        for error in exc.errors
                        or [
                            {
                                "message": str(exc),
                                "code": "invalid",
                                "recoverable": True,
                            }
                        ]
                    )
                    continue
                references.extend(
                    (slug, index, error_path, include_path, step_index, name, is_skill)
                    for included, include_path in reached
                    for step_index, _field, name, is_skill in _step_references(included)
                )
        unresolvable_skills = await self._unresolvable_skills(
            {name.lower() for *_rest, name, is_skill in references if is_skill}
        )

        for slug, root_index, path, include_path, index, name, is_skill in references:
            if is_skill and name.lower() in unresolvable_skills:
                reason = unresolvable_skills[name.lower()]
                if reason is None:
                    message = (
                        f"Step {index} Skill '{name}' is not a built-in or "
                        "deployment Skill."
                    )
                    code = "skill_not_found"
                else:
                    message = f"Step {index} Skill '{name}' cannot resolve: {reason}"
                    code = "skill_dependency_unresolved"
            elif not is_skill and not _is_dispatchable_tool(name):
                message = f"Step {index} Tool '{name}' is not a registered Tool."
                code = "tool_not_found"
            else:
                continue
            error: dict[str, Any] = {"path": path, "code": code, "recoverable": True}
            if include_path is not None:
                message = (
                    f"Included preset at {_format_include_path(include_path)}: "
                    f"{message}"
                )
                error["includePath"] = list(include_path)
            found[slug].append((root_index, {**error, "message": message}))
        return {
            slug: [error for _index, error in sorted(errors, key=lambda item: item[0])]
            for slug, errors in found.items()
        }

    def _validate_inputs_schema(
        self, inputs_schema: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]]:
        if inputs_schema is None:
            return []
        validated: list[dict[str, Any]] = []
        names: set[str] = set()
        for raw_input in inputs_schema:
            if not isinstance(raw_input, dict):
                raise PresetValidationError("Template inputs must be objects.")
            name = str(raw_input.get("name") or "").strip()
            label = str(raw_input.get("label") or "").strip()
            input_type = str(raw_input.get("type") or "text").strip().lower()
            if not name:
                raise PresetValidationError("Template inputs require non-empty names.")
            if name in names:
                raise PresetValidationError(
                    f"Duplicate template input '{name}' is not allowed."
                )
            if not label:
                raise PresetValidationError(
                    f"Template input '{name}' requires a non-empty label."
                )
            if input_type not in _SUPPORTED_INPUT_TYPES:
                supported = ", ".join(sorted(_SUPPORTED_INPUT_TYPES))
                raise PresetValidationError(
                    f"Template input '{name}' has unsupported type '{input_type}'. "
                    f"Supported: {supported}"
                )
            options = raw_input.get("options")
            if input_type == "enum":
                if not isinstance(options, list) or len(options) == 0:
                    raise PresetValidationError(
                        f"Enum input '{name}' requires a non-empty options list."
                    )
                normalized_options = [
                    str(item).strip() for item in options if str(item).strip()
                ]
                if not normalized_options:
                    raise PresetValidationError(
                        f"Enum input '{name}' requires at least one non-empty option."
                    )
            else:
                normalized_options = []
            placeholder = str(raw_input.get("placeholder") or "").strip()
            default_value = raw_input.get("default")
            if _contains_secret_like_default(
                default_value, raw_input.get("schema") or {}
            ):
                raise PresetValidationError(
                    f"Template input '{name}' has a secret-like default value."
                )
            schema_value = raw_input.get("schema")
            if schema_value is not None and not isinstance(schema_value, dict):
                raise PresetValidationError(
                    f"Template input '{name}' schema must be an object."
                )
            ui_schema_value = raw_input.get("uiSchema") or raw_input.get("ui_schema")
            if ui_schema_value is not None and not isinstance(ui_schema_value, dict):
                raise PresetValidationError(
                    f"Template input '{name}' uiSchema must be an object."
                )
            names.add(name)
            validated.append(
                {
                    "name": name,
                    "label": label,
                    "type": input_type,
                    "required": bool(raw_input.get("required", False)),
                    "default": default_value,
                    **({"options": normalized_options} if normalized_options else {}),
                    **({"placeholder": placeholder} if placeholder else {}),
                    **(
                        {"schema": dict(schema_value)}
                        if isinstance(schema_value, dict)
                        else {}
                    ),
                    **(
                        {"uiSchema": dict(ui_schema_value)}
                        if isinstance(ui_schema_value, dict)
                        else {}
                    ),
                }
            )
        return validated

    def _validate_template_steps(
        self, steps: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]]:
        if not steps:
            raise PresetValidationError("Template steps must not be empty.")
        validated: list[dict[str, Any]] = []
        include_aliases: set[str] = set()
        for index, raw_step in enumerate(steps, start=1):
            if not isinstance(raw_step, dict):
                raise PresetValidationError(
                    f"Step {index} must be an object with instructions and optional skill."
                )
            raw_step = dict(raw_step)
            if raw_step.get("scope") or raw_step.get("scopeRef"):
                raise PresetValidationError(
                    "Preset composition no longer accepts human scope; select an instance preset."
                )
            raw_step.pop("version", None)
            raw_step.pop("presetVersion", None)
            blocked = sorted(
                key for key in raw_step if str(key).strip() in _FORBIDDEN_STEP_KEYS
            )
            if blocked:
                raise PresetValidationError(
                    f"Step {index} uses forbidden keys: {', '.join(blocked)}."
                )
            kind = str(raw_step.get("kind") or _STEP_KIND).strip().lower()
            if kind not in _STEP_KINDS:
                raise PresetValidationError(
                    f"Step {index} kind must be one of: {', '.join(_STEP_KINDS)}."
                )
            if kind == _SECURITY_PLAN_RUN_KIND:
                unsupported = sorted(
                    str(key)
                    for key in raw_step
                    if str(key).strip() not in _SECURITY_PLAN_RUN_KEYS
                )
                if unsupported or not raw_step.get("planRef"):
                    raise PresetValidationError(
                        f"Step {index} security-plan-run names planRef and optional "
                        "assessmentRef, launchBindings, excludedJobs and "
                        "previousAssessmentRef only."
                    )
                validated.append({**raw_step, "kind": _SECURITY_PLAN_RUN_KIND})
                continue
            if kind == _INCLUDE_KIND:
                unsupported = sorted(
                    key
                    for key in raw_step
                    if str(key).strip() not in _INCLUDE_STEP_KEYS
                )
                if unsupported:
                    raise PresetValidationError(
                        f"Step {index} include uses unsupported keys: "
                        f"{', '.join(unsupported)}."
                    )
                include_slug = _normalize_slug(str(raw_step.get("slug") or ""))
                include_alias = _normalize_slug(str(raw_step.get("alias") or ""))
                if include_alias in include_aliases:
                    raise PresetValidationError(
                        f"Step {index} include alias '{include_alias}' is duplicated."
                    )
                include_aliases.add(include_alias)
                include_payload: dict[str, Any] = {
                    "kind": _INCLUDE_KIND,
                    "slug": include_slug,
                    "alias": include_alias,
                }
                input_mapping = raw_step.get(
                    "inputMapping", raw_step.get("input_mapping")
                )
                if input_mapping is not None:
                    if not isinstance(input_mapping, dict):
                        raise PresetValidationError(
                            f"Step {index} include inputMapping must be an object."
                        )
                    include_payload["inputMapping"] = dict(input_mapping)
                annotations = raw_step.get("annotations")
                if annotations is not None:
                    if not isinstance(annotations, dict):
                        raise PresetValidationError(
                            f"Step {index} annotations must be an object when provided."
                        )
                    include_payload["annotations"] = dict(annotations)
                validated.append(include_payload)
                continue
            instructions = str(raw_step.get("instructions") or "").strip()
            if not instructions:
                raise PresetValidationError(
                    f"Step {index} requires non-empty instructions."
                )
            step_type = _normalize_step_type(raw_step, index=index)
            step_payload: dict[str, Any] = {
                "type": step_type,
                "instructions": instructions,
            }
            step_id = str(raw_step.get("id") or "").strip()
            if step_id:
                step_payload["id"] = step_id
            original_step_id = str(raw_step.get("originalStepId") or "").strip()
            if original_step_id:
                step_payload["originalStepId"] = original_step_id
            title = str(raw_step.get("title") or "").strip()
            if title:
                step_payload["title"] = title
            if "slug" in raw_step and str(raw_step.get("slug") or "").strip():
                step_payload["slug"] = str(raw_step.get("slug")).strip()
            if step_type == _STEP_TYPE_TOOL:
                if raw_step.get("skill") is not None:
                    raise PresetValidationError(
                        f"Step {index} Tool step must not include a skill payload."
                    )
                if raw_step.get("preset") is not None:
                    raise PresetValidationError(
                        f"Step {index} Tool step must not include a preset payload."
                    )
                step_payload["tool"] = _normalize_tool_payload(
                    raw_step.get("tool"), index=index
                )
            elif step_type == _STEP_TYPE_SKILL:
                if raw_step.get("tool") is not None:
                    raise PresetValidationError(
                        f"Step {index} Skill step must not include a tool payload."
                    )
                if raw_step.get("preset") is not None:
                    raise PresetValidationError(
                        f"Step {index} Skill step must not include a preset payload."
                    )
                step_payload["skill"] = _normalize_skill_payload(
                    raw_step.get("skill"), index=index
                )
            else:
                if (
                    raw_step.get("tool") is not None
                    or raw_step.get("skill") is not None
                ):
                    raise PresetValidationError(
                        f"Step {index} Preset step must not include tool or skill payloads."
                    )
                step_payload["preset"] = _normalize_preset_payload(
                    raw_step.get("preset"), index=index
                )
            annotations = raw_step.get("annotations")
            if annotations is not None:
                if not isinstance(annotations, dict):
                    raise PresetValidationError(
                        f"Step {index} annotations must be an object when provided."
                    )
                step_payload["annotations"] = dict(annotations)
            step_payload.update(
                {
                    str(key).strip(): value
                    for key, value in raw_step.items()
                    if str(key).strip() and str(key).strip() not in _STEP_RESERVED_KEYS
                }
            )
            validated.append(step_payload)
        return validated

    async def _resolve_include_target(
        self,
        include: Mapping[str, Any],
        *,
        path: list[str],
        visited: set[str],
        candidates: Mapping[str, Preset] | None = None,
    ) -> tuple[Preset, str, list[str]]:
        """Resolve one include using the same authority rules for every reader.

        Authoring passes the definitions it is about to store as
        ``candidates``; they take the place of their stored rows.
        """
        include_slug = _normalize_slug(str(include.get("slug") or ""))
        include_alias = _normalize_slug(str(include.get("alias") or ""))
        include_path = [
            *path,
            _template_path_label(
                slug=include_slug,
                alias=include_alias,
            ),
        ]
        target_key = include_slug
        if target_key in visited:
            message = (
                "Preset include cycle detected at "
                f"{_format_include_path(include_path)}."
            )
            raise _include_tree_error(
                message=message,
                code="preset_include_cycle",
                include_path=include_path,
            )
        child_template = (candidates or {}).get(include_slug)
        try:
            if child_template is None:
                child_template = await self._get_instance_template(slug=include_slug)
        except PresetError as exc:
            message = (
                f"Preset include target unavailable at "
                f"{_format_include_path(include_path)}: {exc}"
            )
            raise _include_tree_error(
                message=message,
                code="preset_include_missing",
                include_path=include_path,
            ) from exc
        if child_template.release_status is PresetReleaseStatus.INACTIVE:
            message = (
                f"Preset include target is inactive at "
                f"{_format_include_path(include_path)}."
            )
            raise _include_tree_error(
                message=message,
                code="preset_include_inactive",
                include_path=include_path,
            )
        return child_template, include_alias, include_path

    async def _security_plan_run_steps(
        self,
        source_index: int,
        source_step: Mapping[str, Any],
        *,
        variables: dict[str, Any],
        artifact_access: Any,
    ) -> list[tuple[int, Any, dict[str, Any], dict | None]]:
        """Derive the steps of one retained plan for the shared step path.

        Plan content stays data: each derived step is a native template over
        step-local variables, so no plan string is rendered as a template.
        """
        from moonmind.security import security_plan_run as plan_run
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactError,
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        declared = _render_value(
            self._template_env, dict(source_step), variables=variables
        )
        plan_ref = str(declared.get("planRef") or "").strip()
        if not re.fullmatch(r"art_[A-Za-z0-9_-]+", plan_ref):
            raise PresetValidationError(
                "Select a retained security plan artifact (art_...) to run."
            )
        if artifact_access is None:
            raise PresetValidationError(
                "A security plan run reads its retained plan with the operator's "
                "authority; expand it from Create or the operator API."
            )
        try:
            artifacts = TemporalArtifactService(
                TemporalArtifactRepository(self._session)
            )
            _artifact, links, _pinned, _policy = await artifacts.get_metadata(
                artifact_id=plan_ref, access=artifact_access
            )
            if not any(link.link_type == "security.plan" for link in links):
                raise PresetValidationError(
                    "planRef is not a retained security plan; run the plan's "
                    "security.plan or security.assess step first."
                )
            _artifact, raw = await artifacts.read(
                artifact_id=plan_ref, access=artifact_access
            )
            plan, identity = plan_run.read_plan(raw)
            bindings, excluded = plan_run.parse_run_inputs(
                declared.get("launchBindings"), declared.get("excludedJobs")
            )
            launch, skipped = plan_run.derive_plan_run(
                plan,
                assessment_ref=declared.get("assessmentRef") or None,
                bindings=bindings,
                excluded=excluded,
            )
        except PresetValidationError:
            raise
        except TemporalArtifactError:
            raise PresetValidationError(
                "The retained security plan is missing or unreadable."
            ) from None
        except ValueError as exc:
            raise PresetValidationError(f"Security plan run: {exc}") from None
        kinds = {job.id: job.kind for job in plan.jobs}
        # Agent-free jobs are their typed container job as a tool step, so
        # they run even when the evidence-processing policy keeps evidence
        # from models; others include their technical preset.
        steps: list[dict[str, Any]] = [
            (
                plan_run.tool_job_step(job_id, identity, kinds[job_id], value)
                if preset == plan_run.CONTAINER_TOOL
                else {
                    "kind": _INCLUDE_KIND,
                    "slug": preset,
                    "alias": f"plan-job-{job_id}",
                    "inputMapping": {
                        "goal": f"Planned job {job_id} of security plan {identity}.",
                        "assessment": value,
                    },
                }
            )
            for job_id, preset, value in launch
        ]
        steps.append(
            plan_run.conclusion_step(
                plan,
                plan_ref=plan_ref,
                identity=identity,
                excluded=skipped,
                previous_assessment_ref=declared.get("previousAssessmentRef") or None,
            )
        )
        step_variables = {**variables, "securityPlanRun": {"steps": steps}}
        overlays = [
            (
                None
                if preset == plan_run.CONTAINER_TOOL
                else plan_run.job_step_overlay(job_id, identity)
            )
            for job_id, preset, _ in launch
        ] + [None]
        return [
            (
                source_index,
                "{{ securityPlanRun.steps[%d] }}" % index,
                step_variables,
                overlay,
            )
            for index, overlay in enumerate(overlays)
        ]

    async def _declared_descendants(
        self,
        template: Preset,
        *,
        path: list[str],
        visited: set[str],
        candidates: Mapping[str, Preset] | None = None,
    ) -> list[tuple[Preset, list[str]]]:
        """Resolve the enabled include graph below ``template``, depth first.

        Reads the current declared graph without rendering or mutating a
        plan, and returns each reached definition with its include path.
        """
        reached: list[tuple[Preset, list[str]]] = []
        for index, step in enumerate(template.steps or [], start=1):
            if not _preset_step_enabled(step.get("enabled", True)):
                continue
            include, _field = _declared_include(step, index=index)
            if include is None:
                continue
            child, _alias, child_path = await self._resolve_include_target(
                include,
                path=path,
                visited=visited,
                candidates=candidates,
            )
            reached.append((child, child_path))
            reached.extend(
                await self._declared_descendants(
                    child,
                    path=child_path,
                    visited={*visited, child.slug},
                    candidates=candidates,
                )
            )
        return reached

    async def _current_declared_capabilities(
        self,
        template: Preset,
        *,
        path: list[str],
        visited: set[str],
    ) -> list[str]:
        """Read the current declared graph without rendering or mutating a plan."""
        reached = await self._declared_descendants(template, path=path, visited=visited)
        return _normalize_capabilities(
            [
                capability
                for definition in (template, *(child for child, _path in reached))
                for capability in definition.required_capabilities or []
            ]
        )

    async def _expand_preset_steps(
        self,
        *,
        template: Preset,
        variables: dict[str, Any],
        root_slug: str,
        root_inputs: dict[str, Any],
        root_max_step_count: int,
        enforce_limit: bool,
        path: list[str],
        visited: set[str],
        resolved_steps: list[dict[str, Any]],
        alias: str | None = None,
        input_mapping: dict[str, Any] | None = None,
        artifact_access: Any = None,
    ) -> dict[str, Any]:
        inputs = variables["inputs"]
        if (
            template.slug == "pr-review-resolve"
            and inputs.get("review_only") is True
            and inputs.get("review_provider") == "none"
        ):
            message = (
                "Review only requires a fresh automated reviewer; "
                "choose Codex or turn off Review only."
            )
            raise PresetValidationError(
                message,
                errors=[
                    {
                        "path": "preset.inputs.review_provider",
                        "message": message,
                        "code": "invalid_review_provider",
                        "recoverable": True,
                    }
                ],
            )
        node: dict[str, Any] = {
            "slug": template.slug,
            "digest": _preset_digest(template),
            "path": list(path),
            "stepIds": [],
            "includes": [],
            "requiredCapabilities": _normalize_capabilities(
                list(template.required_capabilities or [])
            ),
        }
        if alias:
            node["alias"] = alias
        if input_mapping:
            node["inputMapping"] = dict(input_mapping)

        source_steps: list[tuple[int, Any, dict[str, Any], dict | None]] = []
        for source_index, source_step in enumerate(template.steps or [], start=1):
            if (
                isinstance(source_step, Mapping)
                and source_step.get("kind") == _SECURITY_PLAN_RUN_KIND
            ):
                source_steps.extend(
                    await self._security_plan_run_steps(
                        source_index,
                        source_step,
                        variables=variables,
                        artifact_access=artifact_access,
                    )
                )
            else:
                source_steps.append((source_index, source_step, variables, None))
        for source_index, source_step, step_variables, overlay in source_steps:
            rendered = _render_value(
                self._template_env, source_step, variables=step_variables
            )
            if not isinstance(rendered, dict):
                raise PresetValidationError(
                    f"Expanded step at {_format_include_path(path)} must be an object."
                )
            if not _preset_step_enabled(rendered.pop("enabled", True)):
                continue
            rendered.pop("version", None)
            rendered.pop("presetVersion", None)
            kind = str(rendered.get("kind") or _STEP_KIND).strip().lower()
            if (
                kind == _STEP_KIND
                and str(rendered.get("type") or "").strip().lower() == _STEP_TYPE_PRESET
            ):
                rendered = _preset_step_to_include(rendered, index=source_index)
                rendered.pop("version", None)
                rendered.pop("presetVersion", None)
                kind = _INCLUDE_KIND
            if kind == _INCLUDE_KIND:
                child_template, include_alias, include_path = (
                    await self._resolve_include_target(
                        rendered,
                        path=path,
                        visited=visited,
                    )
                )
                target_key = child_template.slug
                input_mapping = rendered.get("inputMapping") or {}
                if not isinstance(input_mapping, dict):
                    message = (
                        f"Preset include inputMapping must be an object at "
                        f"{_format_include_path(include_path)}."
                    )
                    raise _include_tree_error(
                        message=message,
                        code="preset_include_input_mapping_invalid",
                        include_path=include_path,
                    )
                try:
                    child_schema = _effective_template_inputs(
                        child_template, variables.get("context")
                    )
                    submitted_child_inputs = _apply_contextual_input_overrides(
                        slug=child_template.slug,
                        inputs_schema=child_schema,
                        submitted=dict(input_mapping),
                        context=variables.get("context"),
                        annotations=child_template.annotations or {},
                    )
                    child_inputs = self._resolve_inputs(
                        schema=child_schema,
                        submitted=submitted_child_inputs,
                    )
                except PresetValidationError as exc:
                    message = (
                        f"Preset include input mapping is incompatible at "
                        f"{_format_include_path(include_path)}: {exc}"
                    )
                    raise _include_tree_error(
                        message=message,
                        code="preset_include_input_mapping_invalid",
                        include_path=include_path,
                    ) from exc
                child_variables = {
                    **variables,
                    "inputs": child_inputs,
                }
                first_child_step = len(resolved_steps)
                child_node = await self._expand_preset_steps(
                    template=child_template,
                    variables=child_variables,
                    root_slug=root_slug,
                    root_inputs=root_inputs,
                    root_max_step_count=root_max_step_count,
                    enforce_limit=enforce_limit,
                    path=include_path,
                    visited={*visited, target_key},
                    resolved_steps=resolved_steps,
                    alias=include_alias,
                    input_mapping=child_inputs,
                    artifact_access=artifact_access,
                )
                if overlay is not None:
                    for child_step in resolved_steps[first_child_step:]:
                        _apply_security_plan_job_overlay(child_step, overlay)
                node["includes"].append(child_node)
                node["stepIds"].extend(child_node["stepIds"])
                continue

            if kind != _STEP_KIND:
                raise PresetValidationError(
                    f"Expanded step kind must be one of: {', '.join(_STEP_KINDS)}."
                )
            blocked = sorted(
                key for key in rendered if str(key).strip() in _FORBIDDEN_STEP_KEYS
            )
            if blocked:
                raise PresetValidationError(
                    f"Expanded step uses forbidden keys at {_format_include_path(path)}: "
                    f"{', '.join(blocked)}."
                )
            instructions = str(rendered.get("instructions") or "").strip()
            if not instructions:
                raise PresetValidationError(
                    f"Expanded step instructions may not be empty at "
                    f"{_format_include_path(path)}."
                )
            step_type = _normalize_step_type(rendered, index=source_index)
            next_index = len(resolved_steps) + 1
            if enforce_limit and next_index > root_max_step_count:
                message = (
                    f"Template expansion exceeded max_step_count={root_max_step_count} "
                    f"at {_format_include_path(path)}."
                )
                raise _include_tree_error(
                    message=message,
                    code="preset_include_limit_exceeded",
                    include_path=path,
                )
            step_payload: dict[str, Any] = {
                "id": _build_step_id(
                    slug=root_slug,
                    index=next_index,
                    inputs=root_inputs,
                ),
                "type": step_type,
                "instructions": instructions,
                "presetProvenance": {
                    "root": {"slug": root_slug},
                    "source": {
                        "slug": template.slug,
                        "presetDigest": _preset_digest(template),
                        "stepIndex": source_index,
                    },
                    "path": list(path),
                },
                "source": {
                    "kind": "preset-derived",
                    "presetSlug": template.slug,
                    "presetDigest": _preset_digest(template),
                    "includePath": list(path),
                },
            }
            original_step_id = _source_original_step_id(rendered)
            if original_step_id:
                step_payload["presetProvenance"]["source"][
                    "originalStepId"
                ] = original_step_id
                step_payload["source"]["originalStepId"] = original_step_id
            if alias:
                step_payload["presetProvenance"]["alias"] = alias
            title = str(rendered.get("title") or "").strip()
            if title:
                step_payload["title"] = title
            annotations = rendered.get("annotations")
            if annotations is not None:
                if not isinstance(annotations, dict):
                    raise PresetValidationError(
                        f"Expanded step annotations must be an object at "
                        f"{_format_include_path(path)}."
                    )
                step_payload["annotations"] = dict(annotations)
            if step_type == _STEP_TYPE_TOOL:
                if rendered.get("skill") is not None:
                    raise PresetValidationError(
                        f"Expanded Tool step must not include a skill payload at "
                        f"{_format_include_path(path)}."
                    )
                step_payload["tool"] = _normalize_tool_payload(
                    rendered.get("tool"), index=source_index
                )
            else:
                if rendered.get("tool") is not None:
                    raise PresetValidationError(
                        f"Expanded Skill step must not include a tool payload at "
                        f"{_format_include_path(path)}."
                    )
                step_payload["skill"] = _normalize_skill_payload(
                    rendered.get("skill"), index=source_index
                )
                _promote_skill_runtime(step_payload)
                assessment = (step_payload.get("annotations") or {}).get(
                    "securityAssessment"
                )
                if (
                    isinstance(assessment, dict)
                    and assessment.get("phase") == "collect"
                ):
                    from moonmind.security.assessment_preset_inputs import (
                        ASSESSMENT_INPUT_CONTRACTS,
                        assessment_job_spec,
                    )

                    if assessment.get("kind") in ASSESSMENT_INPUT_CONTRACTS:
                        job_spec = assessment_job_spec(
                            assessment["kind"], assessment["admission"]
                        )
                        assessment["jobSpec"] = job_spec
                        step_payload["skill"]["args"]["job_spec"] = job_spec
            step_payload.update(
                {
                    str(key).strip(): value
                    for key, value in rendered.items()
                    if str(key).strip() and str(key).strip() not in _STEP_RESERVED_KEYS
                }
            )
            resolved_steps.append(step_payload)
            node["stepIds"].append(step_payload["id"])
        return node

    async def expand_template(
        self,
        *,
        slug: str,
        inputs: dict[str, Any],
        context: dict[str, Any] | None = None,
        options: ExpandOptions | None = None,
    ) -> dict[str, Any]:

        template = await self._get_instance_template(
            slug=_normalize_slug(slug),
        )

        effective_context = dict(context or {})
        if not _repository_from_context(effective_context):
            input_repository = (inputs or {}).get("repository") or (inputs or {}).get(
                "repo"
            )
            if isinstance(input_repository, str) and input_repository.strip():
                effective_context["repository"] = input_repository.strip()
                effective_context["repo"] = input_repository.strip()
        effective_schema = _effective_template_inputs(template, effective_context)
        submitted_inputs = _apply_contextual_input_overrides(
            slug=template.slug,
            inputs_schema=effective_schema,
            submitted=dict(inputs or {}),
            context=effective_context,
            annotations=template.annotations or {},
        )
        removed_batch_inputs = sorted(
            name
            for name in _REMOVED_BATCH_WORKFLOWS_INPUTS
            if template.slug == _BATCH_WORKFLOWS_SLUG and name in submitted_inputs
        )
        for name in removed_batch_inputs:
            submitted_inputs.pop(name, None)
        validated_inputs = self._resolve_inputs(
            schema=effective_schema,
            submitted=submitted_inputs,
        )
        _validate_breakdown_source_inputs(
            slug=template.slug,
            inputs=validated_inputs,
        )
        variables = {
            "inputs": validated_inputs,
            "context": effective_context,
            "now": datetime.now(UTC).isoformat(),
            "iso_today": datetime.now(UTC).date().isoformat(),
        }

        resolved_steps: list[dict[str, Any]] = []
        warnings: list[str] = []
        enforce_limit = options.should_enforce_step_limit if options else True
        max_step_count = max(int(template.max_step_count or 25), 1)
        root_path = [_template_path_label(slug=template.slug)]
        composition = await self._expand_preset_steps(
            template=template,
            variables=variables,
            root_slug=template.slug,
            root_inputs=validated_inputs,
            root_max_step_count=max_step_count,
            enforce_limit=enforce_limit,
            path=root_path,
            visited={template.slug},
            resolved_steps=resolved_steps,
            artifact_access=options.artifact_access if options else None,
        )
        _validate_moonspec_remediation_topology(resolved_steps)
        authored_presets = _authored_presets_from_composition(composition)

        template_caps = _normalize_capabilities(
            list(template.required_capabilities or [])
            + _composition_capabilities(composition)
            + [
                cap
                for step in resolved_steps
                for cap in _extract_step_capabilities(step)
            ]
        )
        workflow_publish = (template.annotations or {}).get("workflowPublish")
        if workflow_publish is not None and not isinstance(workflow_publish, Mapping):
            raise PresetValidationError(
                "Template workflowPublish annotation must be an object."
            )
        if isinstance(workflow_publish, Mapping):
            # Workflow-level publish policy may reference validated inputs the
            # same way steps do, so operator-facing controls such as merge
            # method or a review-cycle budget stay in one declarative place.
            workflow_publish = _render_value(
                self._template_env,
                dict(workflow_publish),
                variables=variables,
            )
        annotations = template.annotations or {}
        checkpoint_branching = annotations.get(
            "checkpointBranching"
        ) or annotations.get("checkpoint_branching")
        if checkpoint_branching is not None:
            checkpoint_branching = _normalize_checkpoint_branching_policy(
                checkpoint_branching
            )

        if template.release_status is PresetReleaseStatus.INACTIVE:
            warnings.append("Template is marked inactive.")

        applied_at = datetime.now(UTC).isoformat()
        logger.info(
            "preset_catalog.expand",
            extra={
                "slug": template.slug,
                "steps": len(resolved_steps),
            },
        )
        expanded_payload = {
            "steps": resolved_steps,
            "composition": composition,
            "authoredPresets": authored_presets,
            "appliedTemplate": {
                "slug": template.slug,
                "presetDigest": _preset_digest(template),
                "inputs": validated_inputs,
                "stepIds": [step["id"] for step in resolved_steps],
                "appliedAt": applied_at,
                "composition": composition,
                "authoredPresets": authored_presets,
            },
            "capabilities": template_caps,
            "warnings": warnings,
        }
        if isinstance(workflow_publish, Mapping):
            expanded_payload["publish"] = dict(workflow_publish)
        if isinstance(checkpoint_branching, Mapping):
            expanded_payload["checkpointBranching"] = dict(checkpoint_branching)
        # MoonLadderStudios/MoonMind#4099: preserve the opt-in title-enrichment
        # declaration through expansion so the admitted plan snapshot carries
        # it to the workflow (which owns the enrichment transition).
        title_enrichment = _normalize_title_enrichment_policy(
            annotations.get("titleEnrichment") or annotations.get("title_enrichment")
        )
        if title_enrichment is not None:
            expanded_payload["titleEnrichment"] = {
                **title_enrichment,
                # Expansion-populated (not authored): the frozen preset label
                # the workflow renders "<base>: #<number>" from, and the slug
                # the opt-in scope check matches.
                "presetTitle": str(template.title or "").strip(),
                "presetSlug": str(template.slug or "").strip(),
            }
        # Materialize the response before committing preferences: callers may
        # use sessions that expire ORM instances on commit.
        if options is None or options.records_recent_use:
            await self.record_recent(template_id=template.id)
        return expanded_payload

    def _resolve_inputs(
        self,
        *,
        schema: list[dict[str, Any]],
        submitted: dict[str, Any],
    ) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for definition in schema:
            name = str(definition.get("name") or "").strip()
            input_type = str(definition.get("type") or "text").strip().lower()
            required = bool(definition.get("required", False))
            default = definition.get("default")
            raw_value = submitted[name] if name in submitted else default
            if raw_value in (None, "") and required:
                raise PresetValidationError(
                    f"Missing required template input '{name}'.",
                    errors=[
                        {
                            "path": f"preset.inputs.{name}",
                            "message": f"{definition.get('label') or name} is required.",
                            "code": "required",
                            "recoverable": True,
                        }
                    ],
                )
            if raw_value in (None, ""):
                resolved[name] = raw_value
                continue
            field_schema = definition.get("schema")
            if isinstance(field_schema, dict) and field_schema.get("type") == "array":
                item_schema = field_schema.get("items") or {}
                valid = isinstance(raw_value, list)
                if valid:
                    valid = (
                        len(raw_value) >= field_schema.get("minItems", 0)
                        and len(raw_value)
                        <= field_schema.get("maxItems", len(raw_value))
                        and all(
                            _value_matches_input_schema(item_schema, item)
                            for item in raw_value
                        )
                    )
                if not valid or _contains_secret_like_value(raw_value):
                    raise PresetValidationError(
                        f"Input '{name}' must be an array matching its item schema without secret-like values.",
                        errors=[
                            {
                                "path": f"preset.inputs.{name}",
                                "message": f"{definition.get('label') or name} must match its array schema.",
                                "code": "invalid_type",
                                "recoverable": True,
                            }
                        ],
                    )
                resolved[name] = list(raw_value)
                continue
            if isinstance(field_schema, dict) and field_schema.get("type") == "object":
                if not isinstance(raw_value, dict):
                    raise PresetValidationError(
                        f"Input '{name}' must be an object.",
                        errors=[
                            {
                                "path": f"preset.inputs.{name}",
                                "message": f"{definition.get('label') or name} must be an object.",
                                "code": "invalid_type",
                                "recoverable": True,
                            }
                        ],
                    )
                object_value = _nested_schema_defaults(field_schema, raw_value)
                nested_errors: list[dict[str, Any]] = []
                properties = field_schema.get("properties")
                property_schemas = properties if isinstance(properties, dict) else {}
                for required_key in field_schema.get("required") or []:
                    key = str(required_key or "").strip()
                    if not key:
                        continue
                    nested = object_value.get(key)
                    if nested in (None, ""):
                        nested_schema = property_schemas.get(key)
                        title = (
                            nested_schema.get("title")
                            if isinstance(nested_schema, dict)
                            else None
                        )
                        label = str(
                            title or f"{definition.get('label') or name} {key}"
                        ).strip()
                        if key == "key" and name == "jira_issue":
                            message = "Jira issue key is required."
                        else:
                            message = f"{label} is required."
                        nested_errors.append(
                            {
                                "path": f"preset.inputs.{name}.{key}",
                                "message": message,
                                "code": "required",
                                "recoverable": True,
                            }
                        )
                if nested_errors:
                    raise PresetValidationError(
                        f"Input '{name}' failed schema validation.",
                        errors=nested_errors,
                    )
                contract = field_schema.get("x-moonmind-input-contract")
                if contract is not None:
                    from moonmind.security.assessment_preset_inputs import (
                        validate_assessment_input,
                    )

                    try:
                        object_value = validate_assessment_input(contract, object_value)
                    except ValueError as exc:
                        raise PresetValidationError(
                            f"Input '{name}' is not a valid assessment admission.",
                            errors=[
                                {
                                    "path": f"preset.inputs.{name}",
                                    "message": str(exc),
                                    "code": "invalid_assessment_input",
                                    "recoverable": True,
                                }
                            ],
                        ) from exc
                # Known job models forbid unknown fields and carry opaque credential
                # refs. Their declared names (gitleaksOwnsSecrets/passwordField)
                # are not credentials; every supplied value still gets scanned.
                if _contains_secret_like_value(
                    object_value, check_keys=contract is None
                ):
                    raise PresetValidationError(
                        f"Input '{name}' contains a secret-like value.",
                        errors=[
                            {
                                "path": f"preset.inputs.{name}",
                                "message": "Input contains a secret-like value.",
                                "code": "secret_like_value",
                                "recoverable": True,
                            }
                        ],
                    )
                resolved[name] = object_value
                continue
            if input_type == "boolean":
                if type(raw_value) is bool:
                    resolved[name] = raw_value
                else:
                    raise PresetValidationError(
                        f"Input '{name}' must be a boolean value."
                    )
                continue
            if input_type == "enum":
                options = [str(item).strip() for item in definition.get("options", [])]
                candidate = str(raw_value).strip()
                if candidate not in options:
                    raise PresetValidationError(
                        f"Input '{name}' must be one of: {', '.join(options)}."
                    )
                resolved[name] = candidate
                continue
            resolved[name] = (
                str(raw_value)
                if input_type in {"textarea", "markdown"}
                else str(raw_value).strip()
            )
        return resolved

    async def set_favorite(
        self,
        *,
        slug: str,
        auto_commit: bool = True,
    ) -> None:

        template = await self._get_instance_template(
            slug=_normalize_slug(slug),
        )
        dialect_name = self._session.bind.dialect.name if self._session.bind else ""
        favorite_insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}.get(
            dialect_name
        )
        if favorite_insert is None:
            raise PresetValidationError(
                "Instance preferences require PostgreSQL or SQLite."
            )
        await self._session.execute(
            favorite_insert(PresetFavorite)
            .values(template_id=template.id, user_id=None)
            .on_conflict_do_nothing(
                index_elements=["template_id"],
                index_where=PresetFavorite.user_id.is_(None),
            )
        )
        if auto_commit:
            await self._session.commit()
        else:
            await self._session.flush()

    async def record_recent(
        self,
        *,
        template_id: UUID,
        auto_commit: bool = True,
    ) -> None:
        dialect_name = self._session.bind.dialect.name if self._session.bind else ""
        recent_insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}.get(
            dialect_name
        )
        if recent_insert is not None:
            await self._session.execute(
                recent_insert(PresetRecent)
                .values(
                    template_id=template_id,
                )
                .on_conflict_do_update(
                    index_elements=["template_id"],
                    index_where=PresetRecent.user_id.is_(None),
                    set_={"applied_at": datetime.now(UTC)},
                )
            )
        else:
            self._session.add(
                PresetRecent(
                    template_id=template_id,
                )
            )
        await self._session.flush()
        keep_recent_ids = (
            select(PresetRecent.id)
            .where(PresetRecent.user_id.is_(None))
            .order_by(
                PresetRecent.applied_at.desc(),
                PresetRecent.id.desc(),
            )
            .limit(5)
        )
        await self._session.execute(
            delete(PresetRecent).where(
                PresetRecent.user_id.is_(None),
                PresetRecent.id.not_in(keep_recent_ids),
            )
        )
        if auto_commit:
            await self._session.commit()
        else:
            await self._session.flush()
        logger.info(
            "preset_catalog.recent",
            extra={"template_id": str(template_id)},
        )

    async def soft_delete_template(
        self,
        *,
        slug: str,
    ) -> None:

        template = await self._get_instance_template(
            slug=_normalize_slug(slug),
            include_inactive=True,
        )
        template.is_active = False
        await self._session.commit()
        logger.info(
            "preset_catalog.delete",
            extra={
                "slug": slug,
            },
        )

    async def set_release_status(
        self,
        *,
        slug: str,
        release_status: PresetReleaseStatus,
    ) -> dict[str, Any]:

        template = await self._get_instance_template(
            slug=_normalize_slug(slug),
            include_inactive=True,
        )
        template.release_status = release_status
        template.reviewed_at = datetime.now(UTC)
        await self._session.commit()
        await self._session.refresh(template)
        logger.info(
            "preset_catalog.review",
            extra={
                "slug": template.slug,
                "release_status": release_status.value,
            },
        )
        return _serialize_template(
            template=template,
            is_favorite=False,
            recent_applied_at=None,
            include_detail=True,
        )

    async def _require_instance_seed_sync_ready(self) -> None:
        pending = await self._session.execute(
            select(Preset.id).where(Preset.scope_type.is_not(None)).limit(1)
        )
        if pending.first() is not None:
            raise PresetValidationError(
                "Retained preset data requires guarded conversion before seed synchronization. "
                "Resolve the conversion preflight; no replacement presets were created."
            )

    async def import_seed_templates(
        self,
        *,
        seed_dir: Path,
    ) -> int:
        await self._require_instance_seed_sync_ready()
        loaded = load_seed_template_definitions(seed_dir)

        created: dict[str, Preset] = {}
        for item in loaded:
            item = dict(item)
            item.pop("version", None)
            item.pop("presetVersion", None)
            # Deployment provenance: seed-synced rows are deployment-owned
            # catalog entries, which the single-user conversion inventory
            # (#4346) must not mistake for unattested unowned human data.
            # An explicit YAML seedSource is preserved; otherwise the sync
            # stamps its own marker.
            seed_source = item.get("seedSource") or "seed-catalog"
            try:
                template = await self._new_template(
                    slug=str(
                        item.get("slug") or _slugify_from_title(item.get("title", ""))
                    ),
                    title=str(item.get("title") or "").strip(),
                    description=str(item.get("description") or "").strip()
                    or "Seed template.",
                    tags=item.get("tags") or [],
                    inputs_schema=item.get("inputs") or [],
                    steps=item.get("steps") or [],
                    annotations=_normalize_seed_annotations(item),
                    required_capabilities=item.get("requiredCapabilities") or [],
                    release_status=PresetReleaseStatus.ACTIVE,
                    seed_source=seed_source,
                )
            except PresetConflictError:
                # Seed templates are idempotent; an existing conflicting row is skipped.
                continue
            created.setdefault(template.slug, template)
        await self._require_valid_seed_candidates(created, candidates=created)
        for template in created.values():
            await self._add_template(template, auto_commit=False)
        if created:
            await self._session.commit()
        return len(created)

    async def _require_valid_seed_candidates(
        self,
        definitions: Mapping[str, Preset],
        *,
        candidates: Mapping[str, Preset],
    ) -> None:
        """Reject the seed batch, before any row changes, if any seed is invalid."""
        errors = await self._definition_reference_errors(
            definitions, candidates=candidates
        )
        invalid = [
            {**error, "preset": slug}
            for slug, seed_errors in errors.items()
            for error in seed_errors
        ]
        if invalid:
            raise _definition_validation_error(
                invalid, subject=f"Preset seed '{invalid[0]['preset']}' is invalid: "
            )

    async def sync_seed_templates(
        self,
        *,
        seed_dir: Path,
    ) -> SeedSyncResult:
        """Create or refresh seeded templates from YAML definitions.

        Every seed is checked first, with includes resolved against the whole
        candidate set, so forward references need no file order and an invalid
        seed leaves every stored row unchanged.
        """

        await self._require_instance_seed_sync_ready()
        loaded = load_seed_template_definitions(seed_dir)
        created: dict[str, Preset] = {}
        changes: dict[str, tuple[Preset, dict[str, Any]]] = {}

        def stored(template: Preset, field: str) -> Any:
            value = getattr(template, field)
            if field in {"tags", "required_capabilities", "inputs_schema", "steps"}:
                return list(value or [])
            if field == "annotations":
                return dict(value or {})
            if field == "max_step_count":
                return int(value or 0)
            return value

        for item in loaded:
            item = dict(item)
            item.pop("version", None)
            item.pop("presetVersion", None)
            # Record provenance for new seeds. An existing unmarked row may
            # contain operator work and must not be adopted by slug alone.
            seed_source = item.get("seedSource") or "seed-catalog"
            slug = str(item.get("slug") or _slugify_from_title(item.get("title", "")))
            normalized_slug = _normalize_slug(slug)
            title = str(item.get("title") or "").strip()
            description = str(item.get("description") or "").strip() or "Seed template."
            validated_inputs = self._validate_inputs_schema(item.get("inputs") or [])
            validated_steps = self._validate_template_steps(item.get("steps") or [])
            annotations = _normalize_seed_annotations(item)
            derived_capabilities = _normalize_capabilities(
                (item.get("requiredCapabilities") or [])
                + [
                    cap
                    for step in validated_steps
                    for cap in _extract_step_capabilities(step)
                ]
            )

            existing = await self._session.execute(
                select(Preset)
                .where(
                    Preset.slug == normalized_slug,
                    Preset.scope_type.is_(None),
                )
                .limit(1)
            )
            template = existing.scalar_one_or_none()

            if template is None:
                created[normalized_slug] = await self._new_template(
                    slug=normalized_slug,
                    title=title,
                    description=description,
                    tags=item.get("tags") or [],
                    inputs_schema=validated_inputs,
                    steps=validated_steps,
                    annotations=annotations,
                    required_capabilities=derived_capabilities,
                    release_status=PresetReleaseStatus.ACTIVE,
                    seed_source=seed_source,
                )
                continue

            if not _is_deployment_seed(template):
                continue

            try:
                validate_model_selection_authoring(
                    validated_steps, saved_payload=template.steps, field_name="steps"
                )
            except RuntimeIntentValidationError as exc:
                raise PresetValidationError(str(exc)) from exc

            refreshed = {
                "title": title,
                "description": description,
                "tags": _normalize_tag_list(item.get("tags") or []),
                "required_capabilities": list(derived_capabilities),
                "inputs_schema": validated_inputs,
                "steps": validated_steps,
                "annotations": annotations,
                "max_step_count": _template_max_step_count(validated_steps),
                "seed_source": seed_source,
            }
            changed = {
                field: value
                for field, value in refreshed.items()
                if stored(template, field) != value
            }
            if changed:
                changes[normalized_slug] = (template, changed)

        candidates: dict[str, Preset] = dict(created)
        definitions: dict[str, Preset] = dict(created)
        for slug, (template, changed) in changes.items():
            # An unsaved view of the refreshed row; the stored row changes
            # only after the whole batch is valid.
            definitions[slug] = Preset(
                slug=slug,
                scope_type=None,
                steps=changed.get("steps", template.steps),
                required_capabilities=changed.get(
                    "required_capabilities", template.required_capabilities
                ),
                release_status=template.release_status,
                is_active=template.is_active,
            )
            if template.is_active:
                # A soft-deleted row stays unavailable to includes.
                candidates[slug] = definitions[slug]
        await self._require_valid_seed_candidates(definitions, candidates=candidates)

        for template in created.values():
            await self._add_template(template, auto_commit=False)
        for template, changed in changes.values():
            for field, value in changed.items():
                setattr(template, field, value)
        result = SeedSyncResult(created=len(created), updated=len(changes))
        if result.created > 0 or result.updated > 0:
            await self._session.commit()

        return result
