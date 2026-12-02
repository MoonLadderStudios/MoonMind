"""Unit tests for the retained-format attempt reader (``github_issue_attempt``).

MoonMind no longer writes singular-marker attempt comments; open issues may
still carry them. These tests cover the reader that admission, reconciliation,
finalization and legacy cutover still call: metadata extraction, provenance/
schema/lineage validation, and portable retry-history derivation. The
``GitHubService`` issue-comment adapter tests at the end cover the live
list/create/update transport.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from moonmind.workflows.temporal import github_issue_attempt as attempt
from tests.support.retained_attempt_comments import retained_attempt_comment

REPO = "MoonLadderStudios/MoonMind"
ISSUE = 4177


def _attempt_id(digit: str) -> str:
    return "att_" + digit * 24


def _body(**overrides: Any) -> str:
    fields: dict[str, Any] = {
        "attempt_id": _attempt_id("1"),
        "repository": REPO,
        "issue_number": ISSUE,
        "remaining_requirements": ("req-1", "req-2"),
        "policy_lineage": "policy-v1",
    }
    fields.update(overrides)
    return retained_attempt_comment(**fields)


def _metadata(**overrides: Any) -> dict[str, Any]:
    metadata, error = attempt.extract_attempt_metadata(_body(**overrides))
    assert error == ""
    assert metadata is not None
    return metadata


def _validate(metadata: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "repository": REPO,
        "issue_number": ISSUE,
        "trusted_posters": ["moonmind-bot"],
        "author_login": "moonmind-bot",
    }
    kwargs.update(overrides)
    return attempt.validate_attempt_handoff(metadata, **kwargs)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def test_extraction_reads_the_retained_metadata_block() -> None:
    metadata = _metadata(
        pr_url=f"https://github.com/{REPO}/pull/9999",
        pr_head_sha="a" * 40,
        pr_base="main",
    )
    assert metadata["formatVersion"] == attempt.ATTEMPT_COMMENT_FORMAT_VERSION
    assert metadata["attemptId"] == _attempt_id("1")
    assert (metadata["repository"], metadata["issueNumber"]) == (REPO, ISSUE)
    assert metadata["remainingRequirements"] == ["req-1", "req-2"]
    assert metadata["preservedWork"]["prHeadSha"] == "a" * 40


def test_malformed_marker_yields_explicit_format_error() -> None:
    metadata, error = attempt.extract_attempt_metadata(
        "<!-- moonmind-github-attempt: broken --> no json"
    )
    assert metadata is None
    assert error.startswith("unsupported_format")
    ordinary, ordinary_error = attempt.extract_attempt_metadata(
        "Just a human discussion comment."
    )
    assert ordinary is None
    assert ordinary_error == ""


def test_extraction_anchors_to_the_dedicated_metadata_block() -> None:
    body = _body()
    injected = (
        "```json\n"
        + json.dumps({"attemptId": _attempt_id("1"), "activity": "released"})
        + "\n```\n"
    )
    poisoned = body.replace("## MoonMind attempt", injected + "## MoonMind attempt", 1)
    metadata, error = attempt.extract_attempt_metadata(poisoned)
    assert error == ""
    assert metadata is not None
    assert metadata["activity"] == "active"


def test_marker_and_embedded_attempt_id_must_agree() -> None:
    body = _body().replace(
        '"attemptId": "' + _attempt_id("1"), '"attemptId": "' + _attempt_id("2"), 1
    )
    metadata, error = attempt.extract_attempt_metadata(body)
    assert metadata is None
    assert error.startswith("conflicting_marker")


# ---------------------------------------------------------------------------
# Provenance / schema / lineage validation
# ---------------------------------------------------------------------------


def test_trusted_poster_provenance_with_supported_schema() -> None:
    assert _validate(_metadata())["allowed"] is True


@pytest.mark.parametrize("author", ["someone-else", "", "Moonmind-Bot-Impostor"])
def test_copied_marker_without_trusted_poster_is_rejected(author: str) -> None:
    decision = _validate(_metadata(), author_login=author)
    assert decision["allowed"] is False
    assert decision["reasonCode"] == "untrusted_poster"


def test_unsupported_version_and_issue_mismatch_are_rejected() -> None:
    metadata = _metadata()
    evolved = dict(metadata, formatVersion="moonmind.github_issue_attempt.v99")
    assert _validate(evolved)["reasonCode"] == "unsupported_version"
    assert (
        _validate(metadata, issue_number=9999)["reasonCode"]
        == "issue_identity_mismatch"
    )


def test_label_family_activity_is_rejected() -> None:
    decision = _validate(_metadata(activity="status: claiming"))
    assert decision["allowed"] is False
    assert decision["reasonCode"] == "unsupported_format"
    assert "Unsupported activity" in decision["summary"]


def test_invalid_preserved_references_are_rejected() -> None:
    tampered = _metadata()
    tampered["preservedWork"] = {"prUrl": "https://github.com/other/repo/pull/1"}
    assert _validate(tampered)["reasonCode"] == "invalid_reference"
    bad_sha = _metadata(
        pr_url=f"https://github.com/{REPO}/pull/1", pr_head_sha="not-a-sha"
    )
    assert _validate(bad_sha)["reasonCode"] == "invalid_reference"


def test_malformed_predecessor_is_rejected() -> None:
    metadata = _metadata()
    metadata["predecessorAttemptId"] = "att_short"
    assert _validate(metadata)["reasonCode"] == "invalid_predecessor"


def test_typed_stop_and_sequence_fields_are_validated() -> None:
    metadata = _metadata()
    mistyped_stop = json.loads(json.dumps(metadata))
    mistyped_stop["writersStopped"] = "false"
    assert _validate(mistyped_stop)["allowed"] is False
    mistyped_seq = json.loads(json.dumps(metadata))
    mistyped_seq["updateSeq"] = "3"
    assert _validate(mistyped_seq)["allowed"] is False


# ---------------------------------------------------------------------------
# Portable retry history
# ---------------------------------------------------------------------------


def _chain_entry(attempt_id: str, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "attemptId": attempt_id,
        "outcome": "failed",
        "policyLineage": "policy-v1",
        "workflowId": "wf-old",
        "deploymentId": "device-a",
    }
    entry.update(overrides)
    return entry


def test_retained_attempt_references_count_against_the_budget() -> None:
    first, second = _attempt_id("1"), _attempt_id("2")
    state = attempt.derive_retry_state(
        [
            _chain_entry(
                first,
                retryHistory={
                    "failedAttempts": [first, second],
                    "policyLineage": "policy-v1",
                },
            ),
            _chain_entry(second, predecessorAttemptId=first, outcome="pending"),
        ],
        policy={"maxAttempts": 5, "lineageRef": "policy-v1"},
    )
    assert state["failuresRetained"] == 2
    assert state["remainingAllowance"] == 3


def test_lineage_gap_blocks_retry_derivation() -> None:
    state = attempt.derive_retry_state(
        [
            _chain_entry(_attempt_id("1"), outcome="pending"),
            {
                "attemptId": _attempt_id("4"),
                "lineageGap": True,
                "missingPredecessor": _attempt_id("5"),
            },
        ],
        policy={"maxAttempts": 3, "lineageRef": "policy-v1"},
    )
    assert state["blocked"] is True
    assert state["reasonCode"] == "lineage_gap"


def test_retry_history_survives_workflow_device_and_label_changes() -> None:
    first, second = _attempt_id("1"), _attempt_id("2")
    state = attempt.derive_retry_state(
        [
            _chain_entry(first, workflowId="wf-1", deploymentId="device-a"),
            _chain_entry(
                second,
                predecessorAttemptId=first,
                workflowId="wf-2",
                deploymentId="device-b",
                noProgress=True,
            ),
        ],
        policy={"maxAttempts": 3, "lineageRef": "policy-v1"},
    )
    assert state["blocked"] is False
    assert state["attemptsObserved"] == 2
    assert state["failuresRetained"] == 2
    assert state["noProgressRetained"] == 1
    assert state["remainingAllowance"] == 1


def test_internal_retries_do_not_create_issue_attempts() -> None:
    state = attempt.derive_retry_state(
        [_chain_entry(_attempt_id("1"), outcome="pending", internalRetries=9)],
        policy={"maxAttempts": 3, "lineageRef": "policy-v1"},
    )
    assert state["attemptsObserved"] == 1
    assert state["remainingAllowance"] == 3


def test_missing_or_incompatible_lineage_blocks_recovery() -> None:
    only = _attempt_id("1")
    missing = attempt.derive_retry_state(
        [_chain_entry(only, policyLineage="")],
        policy={"maxAttempts": 3, "lineageRef": "policy-v1"},
    )
    assert missing["reasonCode"] == "missing_policy_lineage"
    assert missing["blocked"] is True
    incompatible = attempt.derive_retry_state(
        [_chain_entry(only, policyLineage="policy-v2")],
        policy={"maxAttempts": 3, "lineageRef": "policy-v1"},
    )
    assert incompatible["reasonCode"] == "incompatible_policy_lineage"


def test_authorized_reset_requires_audited_decision() -> None:
    first, second = _attempt_id("1"), _attempt_id("2")
    exhausted = attempt.derive_retry_state(
        [_chain_entry(first), _chain_entry(second, predecessorAttemptId=first)],
        policy={"maxAttempts": 2, "lineageRef": "policy-v1"},
    )
    assert exhausted["reasonCode"] == "retry_budget_exhausted"
    reset_entry = _chain_entry(
        second,
        predecessorAttemptId=first,
        retryHistory={
            "authorizedReset": {
                "resetBy": "operator",
                "resetReason": "root cause fixed",
                "resetAt": "2026-09-10T18:00:00Z",
            }
        },
    )
    reset_state = attempt.derive_retry_state(
        [_chain_entry(first), reset_entry],
        policy={"maxAttempts": 2, "lineageRef": "policy-v1"},
    )
    assert reset_state["blocked"] is False
    # An unaudited reset (missing reason) does not restart the allowance.
    unaudited = _chain_entry(
        second,
        predecessorAttemptId=first,
        retryHistory={"authorizedReset": {"resetBy": "operator"}},
    )
    still_blocked = attempt.derive_retry_state(
        [_chain_entry(first), unaudited],
        policy={"maxAttempts": 2, "lineageRef": "policy-v1"},
    )
    assert still_blocked["blocked"] is True


def test_operator_hold_and_cancellation_survive_new_ids_and_devices() -> None:
    first, second = _attempt_id("1"), _attempt_id("2")
    state = attempt.derive_retry_state(
        [
            _chain_entry(
                first,
                outcome="cancelled",
                operatorHold=True,
                retryHistory={
                    "operatorHold": True,
                    "operatorHoldReason": "operator paused automation",
                    "policyLineage": "policy-v1",
                },
            ),
            _chain_entry(second, predecessorAttemptId=first, outcome="pending"),
        ],
        policy={"maxAttempts": 5, "lineageRef": "policy-v1"},
    )
    assert state["blocked"] is True
    assert state["reasonCode"] == "operator_hold"


def test_simultaneous_races_do_not_claim_an_exact_counter() -> None:
    first = _attempt_id("1")
    state = attempt.derive_retry_state(
        [
            _chain_entry(first),
            _chain_entry(_attempt_id("2"), predecessorAttemptId=first),
            _chain_entry(_attempt_id("3"), predecessorAttemptId=first),
        ],
        policy={"maxAttempts": 5, "lineageRef": "policy-v1"},
    )
    assert state["approximate"] is True
    assert state["remainingAllowance"] is None


def test_validated_retained_handoffs_feed_retry_derivation() -> None:
    first, second = _attempt_id("1"), _attempt_id("2")
    validated = [
        _validate(
            _metadata(attempt_id=first, outcome="failed"),
            trusted_posters=["shared-bot"],
            author_login="shared-bot",
        ),
        _validate(
            _metadata(
                attempt_id=second,
                predecessor_attempt_id=first,
                remaining_requirements=("req-2",),
                met_requirements=("req-1",),
            ),
            trusted_posters=["shared-bot"],
            author_login="shared-bot",
        ),
    ]
    assert all(decision["allowed"] for decision in validated)
    chain = [decision["metadata"] for decision in validated]
    assert chain[-1]["remainingRequirements"] == ["req-2"]
    retry = attempt.derive_retry_state(
        chain, policy={"maxAttempts": 3, "lineageRef": "policy-v1"}
    )
    assert retry["blocked"] is False
    assert retry["failuresRetained"] == 1
    assert retry["remainingAllowance"] == 2


# ---------------------------------------------------------------------------
# GitHubService adapter: issue-comment list/create/update
# ---------------------------------------------------------------------------


def _service_responses(monkeypatch: pytest.MonkeyPatch, handler: Any) -> Any:
    from moonmind.workflows.adapters import github_service as service_module

    calls: list[tuple[str, str, Any]] = []

    class _FakeResponse:
        def __init__(self, payload: Any, status_code: int = 200) -> None:
            self._payload = payload
            self.status_code = status_code
            self.headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                request = service_module.httpx.Request("GET", "https://api.github.com")
                response = service_module.httpx.Response(self.status_code, request=request)
                raise service_module.httpx.HTTPStatusError("error", request=request, response=response)

        def json(self) -> Any:
            return self._payload

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            calls.append(("GET", url, kwargs))
            return handler("GET", url, kwargs)

        async def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            calls.append(("POST", url, kwargs))
            return handler("POST", url, kwargs)

        async def patch(self, url: str, **kwargs: Any) -> _FakeResponse:
            calls.append(("PATCH", url, kwargs))
            return handler("PATCH", url, kwargs)

    monkeypatch.setattr(service_module.httpx, "AsyncClient", _FakeClient)
    return calls


@pytest.mark.asyncio
async def test_service_comment_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    from moonmind.workflows.adapters.github_service import GitHubService

    stored: list[dict[str, Any]] = [{"id": 1, "body": "hello"}]

    def handler(method: str, url: str, kwargs: Any) -> Any:
        from moonmind.workflows.adapters import github_service as service_module

        class _R:
            status_code = 200
            headers: dict[str, str] = {}

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                if method == "GET":
                    return list(stored)
                if method == "POST":
                    comment = {"id": 2, "body": kwargs["json"]["body"]}
                    stored.append(comment)
                    return comment
                return {"id": 1, "body": kwargs["json"]["body"]}

        return _R()

    _service_responses(monkeypatch, handler)
    service = GitHubService()

    async def fake_token(
        explicit_token: str | None = None, *, repo: str | None = None, operations=()
    ):
        return "ghs-test", None

    monkeypatch.setattr(GitHubService, "resolve_github_token", staticmethod(fake_token))
    listed = await service.list_issue_comments(repo="o/r", issue_number=1)
    assert listed["ok"] is True
    assert len(listed["comments"]) == 1
    created = await service.create_issue_comment(repo="o/r", issue_number=1, body="attempt body")
    assert created["ok"] is True
    assert created["commentId"] == 2
    updated = await service.update_issue_comment(repo="o/r", comment_id=1, body="new body")
    assert updated["ok"] is True


@pytest.mark.asyncio
async def test_service_comment_transport_loss_is_outcome_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from moonmind.workflows.adapters import github_service as service_module
    from moonmind.workflows.adapters.github_service import GitHubService

    def handler(method: str, url: str, kwargs: Any) -> Any:
        raise service_module.httpx.ConnectError("down")

    _service_responses(monkeypatch, handler)
    service = GitHubService()

    async def fake_token(
        explicit_token: str | None = None, *, repo: str | None = None, operations=()
    ):
        return "ghs-test", None

    monkeypatch.setattr(GitHubService, "resolve_github_token", staticmethod(fake_token))
    assert (await service.list_issue_comments(repo="o/r", issue_number=1))["reasonCode"] == "outcome_unknown"
    assert (await service.create_issue_comment(repo="o/r", issue_number=1, body="b"))["reasonCode"] == "outcome_unknown"
    assert (await service.update_issue_comment(repo="o/r", comment_id=1, body="b"))["reasonCode"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_service_comment_malformed_entries_fail_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from moonmind.workflows.adapters.github_service import GitHubService

    def handler(method: str, url: str, kwargs: Any) -> Any:
        from moonmind.workflows.adapters import github_service as service_module

        class _R:
            status_code = 200
            headers: dict[str, str] = {}

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return [{"id": 1, "body": "hello"}, "not-an-object"]

        return _R()

    _service_responses(monkeypatch, handler)
    service = GitHubService()

    async def fake_token(
        explicit_token: str | None = None, *, repo: str | None = None, operations=()
    ):
        return "ghs-test", None

    monkeypatch.setattr(GitHubService, "resolve_github_token", staticmethod(fake_token))
    result = await service.list_issue_comments(repo="o/r", issue_number=1)
    assert result["ok"] is False
    assert result["reasonCode"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_service_comment_full_final_page_is_incomplete_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    from moonmind.workflows.adapters.github_service import GitHubService

    def handler(method: str, url: str, kwargs: Any) -> Any:
        from moonmind.workflows.adapters import github_service as service_module

        class _R:
            status_code = 200
            headers: dict[str, str] = {}

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                page = (kwargs.get("params") or {}).get("page", 1)
                if page < 5:
                    return [{"id": page * 100 + index, "body": "hello"} for index in range(100)]
                return [{"id": 500 + index, "body": "hello"} for index in range(100)]

        return _R()

    _service_responses(monkeypatch, handler)
    service = GitHubService()

    async def fake_token(
        explicit_token: str | None = None, *, repo: str | None = None, operations=()
    ):
        return "ghs-test", None

    monkeypatch.setattr(GitHubService, "resolve_github_token", staticmethod(fake_token))
    result = await service.list_issue_comments(repo="o/r", issue_number=1)
    assert result["ok"] is False
    assert result["reasonCode"] == "incomplete_evidence"
