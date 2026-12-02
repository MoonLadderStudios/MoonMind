from collections.abc import Mapping
from typing import Any

# Accepted truthy string forms: 1, true, yes, on
# Accepted falsy string forms:  0, false, no, off
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS = frozenset({"0", "false", "no", "off"})

def _coerce_bool(value: object, *, default: bool) -> bool:
    """Normalize bool-like request values with fallback to ``default``.

    Raises ``ValueError`` for non-None values that cannot be coerced,
    enforcing fail-fast semantics for unsupported runtime inputs.
    """

    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in _TRUTHY_STRINGS:
        return True
    if lowered in _FALSY_STRINGS:
        return False
    raise ValueError(
        f"Unsupported boolean value: {value!r}; "
        f"expected true/false, yes/no, on/off, 1/0, or omit for default"
    )


def merge_automation_candidates(
    parameters: Mapping[str, Any],
    *,
    publish_payload: Mapping[str, Any],
    task_payload: Mapping[str, Any],
) -> tuple[Any, ...]:
    """Preserve the parent workflow's ordered merge-automation inputs."""
    task_publish = task_payload.get("publish")
    return (
        publish_payload.get("mergeAutomation")
        or publish_payload.get("merge_automation"),
        task_payload.get("mergeAutomation") or task_payload.get("merge_automation"),
        (
            task_publish.get("mergeAutomation") or task_publish.get("merge_automation")
            if isinstance(task_publish, Mapping)
            else None
        ),
        parameters.get("mergeAutomation") or parameters.get("merge_automation"),
    )
