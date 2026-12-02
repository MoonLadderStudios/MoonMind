from __future__ import annotations

import pytest

from moonmind.memory.procedural import (
    EvidenceRun,
    ErrorSignature,
    FixPattern,
    extract_error_signature,
    fix_patterns_to_memory_proposals,
)


def test_error_signature_normalizes_dynamic_log_details() -> None:
    first = extract_error_signature(
        "Traceback (most recent call last):\n"
        '  File "/work/agent_jobs/run-a/repo/app.py", line 42, in <module>\n'
        "RuntimeError: provider returned 500 after request 123456"
    )
    second = extract_error_signature(
        "Traceback (most recent call last):\n"
        '  File "/tmp/other/repo/app.py", line 77, in <module>\n'
        "RuntimeError: provider returned 500 after request 999999"
    )

    assert first is not None
    assert second is not None
    assert first.normalized_text == (
        "runtimeerror: provider returned 500 after request <n>"
    )
    assert first.signature_id == second.signature_id


def test_extract_error_signature_ignores_non_error_text() -> None:
    assert extract_error_signature("ordinary progress log\nall good") is None


def test_extract_error_signature_recognizes_common_failure_terms() -> None:
    assert (
        extract_error_signature("setup complete\nConnection refused by provider")
        is not None
    )
    assert extract_error_signature("bash: moonmind: command not found") is not None


def test_fix_patterns_project_to_memory_proposals() -> None:
    signature = extract_error_signature("RuntimeError: docker socket unavailable")
    assert signature is not None
    pattern = FixPattern.from_successful_run(
        signature=signature,
        summary="Use managed-agent local test mode.",
        steps=["Set MOONMIND_FORCE_LOCAL_TESTS=1 for unit tests."],
        evidence=EvidenceRun(workflowId="workflow-1", outcome="succeeded"),
    )

    proposals = fix_patterns_to_memory_proposals([pattern])

    assert proposals == [
        {
            "proposalRef": pattern.pattern_ref,
            "state": "accepted_for_run_context",
            "summary": (
                "Use managed-agent local test mode. Steps: "
                "Set MOONMIND_FORCE_LOCAL_TESTS=1 for unit tests."
            ),
        }
    ]


def test_procedural_memory_rejects_secretish_values() -> None:
    signature = extract_error_signature("RuntimeError: token leaked")
    assert signature is not None

    with pytest.raises(ValueError, match="raw secret material"):
        FixPattern.from_successful_run(
            signature=signature,
            summary="Do not store ghp_unsafe in memory.",
            steps=["Redact the raw token."],
            evidence=EvidenceRun(workflowId="workflow-1", outcome="succeeded"),
        )


def test_procedural_memory_rejects_secret_assignment_values() -> None:
    with pytest.raises(ValueError, match="raw secret material"):
        ErrorSignature.from_text("RuntimeError: token=unsafe-value leaked")

    signature = extract_error_signature("RuntimeError: provider credentials leaked")
    assert signature is not None

    with pytest.raises(ValueError, match="raw secret material"):
        FixPattern.from_successful_run(
            signature=signature,
            summary="Reset the failed provider password=hunter2.",
            steps=["Rotate the token before retrying."],
            evidence=EvidenceRun(workflowId="workflow-1", outcome="succeeded"),
        )
