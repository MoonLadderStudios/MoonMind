"""General-purpose GitHub REST API service.

Provides provider-agnostic pull-request operations used by the ``repo.*``
Temporal activity family and merge automation.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import stat
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Optional, Sequence
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from moonmind.schemas.temporal_models import AutomatedReviewRequestReceiptModel
from moonmind.security.acting_owner import (
    acting_for_run,
    acting_owner,
    current_owner_id,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, owner_scope
from moonmind.workflows.provider_failures import (
    PROVIDER_ERROR_CLASS_RATE_LIMIT,
    ProviderFailureEvent,
    build_provider_failure_event,
    resolve_provider_cooldown_seconds,
)
from pr_resolver_core.review_providers import (
    automated_review_provider_or_raise,
    latest_review_reply,
    latest_review_request,
    normalize_reviewer_login,
    review_requests_after,
)

logger = logging.getLogger(__name__)

# A readiness poll shares the account's REST limit with every other workflow,
# so each paginated readiness read stops here (1,000 items at 100 per page).
GITHUB_READINESS_MAX_PAGES = 10


class GitHubCollectionIncomplete(ValueError):
    """A paginated read reached ``GITHUB_READINESS_MAX_PAGES`` with more pages."""


def _capped_next_page(response: httpx.Response, pages_read: int) -> str | None:
    """Follow ``Link: next`` only while the readiness page cap allows it."""

    url = response.links.get("next", {}).get("url")
    if url and pages_read >= GITHUB_READINESS_MAX_PAGES:
        raise GitHubCollectionIncomplete(
            f"more than {GITHUB_READINESS_MAX_PAGES} pages"
        )
    return url


def _incomplete_evidence_blocker(source: str) -> dict[str, Any]:
    """A truncated collection is unknown evidence, never an empty one."""

    return {
        "kind": "external_state_unavailable",
        "summary": (
            f"GitHub {source} evidence is incomplete: it has more than "
            f"{GITHUB_READINESS_MAX_PAGES} pages."
        ),
        "retryable": False,
        "source": "github",
        "evidenceSource": source,
    }


# ---------------------------------------------------------------------------
# Result models
# ---------------------------------------------------------------------------

class CreatePRResult(BaseModel):
    """Result from ``repo.create_pr``."""

    model_config = ConfigDict(populate_by_name=True)

    url: Optional[str] = Field(None, alias="url")
    created: bool = Field(..., alias="created")
    adopted: bool = Field(False, alias="adopted")
    summary: str = Field(..., alias="summary")
    head_sha: Optional[str] = Field(None, alias="headSha")
    retryable: bool = Field(False, alias="retryable")
    retry_after_seconds: int | None = Field(None, alias="retryAfterSeconds", gt=0)

class MergePRResult(BaseModel):
    """Result from a pull-request merge."""

    model_config = ConfigDict(populate_by_name=True)

    pr_url: str = Field(..., alias="prUrl")
    merged: bool = Field(..., alias="merged")
    merge_sha: Optional[str] = Field(None, alias="mergeSha")
    summary: str = Field(..., alias="summary")

class PullRequestReadinessResult(BaseModel):
    """Compact readiness evidence for one pull request revision."""

    model_config = ConfigDict(populate_by_name=True)

    head_sha: str = Field(..., alias="headSha")
    base_sha: str | None = Field(None, alias="baseSha")
    ready: bool = Field(False, alias="ready")
    pull_request_open: bool | None = Field(None, alias="pullRequestOpen")
    pull_request_merged: bool | None = Field(None, alias="pullRequestMerged")
    checks_reported: bool | None = Field(None, alias="checksReported")
    checks_active_for_review: bool = Field(False, alias="checksActiveForReview")
    checks_complete: bool | None = Field(None, alias="checksComplete")
    checks_passing: bool | None = Field(None, alias="checksPassing")
    automated_review_complete: bool | None = Field(
        None, alias="automatedReviewComplete"
    )
    automated_review_request_comment_id: int | None = Field(
        None, alias="automatedReviewRequestCommentId", gt=0
    )
    automated_review_requested_at: str | None = Field(
        None, alias="automatedReviewRequestedAt"
    )
    automated_review_requests: list[AutomatedReviewRequestReceiptModel] | None = Field(
        None, alias="automatedReviewRequests"
    )
    automated_review_completion_kind: str | None = Field(
        None, alias="automatedReviewCompletionKind"
    )
    automated_review_completion_id: int | None = Field(
        None, alias="automatedReviewCompletionId"
    )
    automated_review_completed_at: str | None = Field(
        None, alias="automatedReviewCompletedAt"
    )
    automated_review_request_failure: dict[str, Any] | None = Field(
        None, alias="automatedReviewRequestFailure", exclude_if=lambda value: value is None
    )
    automated_review_request_stale: bool | None = Field(
        None, alias="automatedReviewRequestStale"
    )
    policy_allowed: bool | None = Field(True, alias="policyAllowed")
    blockers: list[dict[str, Any]] = Field(default_factory=list, alias="blockers")
    # Required check contexts settled for one head and base branch. The gate
    # carries it to its next poll so protection is read once per head.
    required_check_policy: dict[str, Any] | None = Field(
        None, alias="requiredCheckPolicy", exclude_if=lambda value: value is None
    )


class AutomatedReviewRequestResult(BaseModel):
    """Result of posting (or adopting) one automated review request comment."""

    model_config = ConfigDict(populate_by_name=True)

    status: str = Field(..., alias="status")
    provider: str = Field(..., alias="provider")
    command: str = Field(..., alias="command")
    head_sha: str = Field("", alias="headSha")
    observed_head_sha: str | None = Field(None, alias="observedHeadSha")
    request_comment_id: int | None = Field(None, alias="requestCommentId")
    request_comment_url: str | None = Field(None, alias="requestCommentUrl")
    requested_at: str | None = Field(None, alias="requestedAt")
    actor: str | None = Field(None, alias="actor")
    reconciled: bool = Field(False, alias="reconciled")
    retryable: bool = Field(False, alias="retryable")
    summary: str = Field("", alias="summary")


class PullRequestSelectorResult(BaseModel):
    """Canonical result of resolving one PR number, URL, or head branch."""

    model_config = ConfigDict(populate_by_name=True)

    resolved: bool = False
    pr_number: int | None = Field(None, alias="prNumber")
    pr_url: str | None = Field(None, alias="prUrl")
    selector_type: str = Field(..., alias="selectorType")
    reason_code: str = Field(..., alias="reasonCode")
    summary: str


class PullRequestReconciliation(BaseModel):
    """Read-only observation of one head/base publication's PR outcome."""

    model_config = ConfigDict(populate_by_name=True)

    state: Literal[
        "absent", "matched", "mismatched", "closed", "merged", "unavailable"
    ]
    url: str | None = None
    number: int | None = None
    head_sha: str | None = Field(None, alias="headSha")
    retryable: bool = False
    summary: str = ""


@dataclass(frozen=True, slots=True)
class GitHubPermissionProfile:
    profile_id: str
    required_permissions: dict[str, str]
    optional_permissions: dict[str, str]

# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

_GITHUB_PR_URL_RE = re.compile(
    r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)"
)
_CONFLICTING_MERGEABLE_STATES = {"dirty"}
_CONFLICTING_MERGE_STATE_STATUSES = {"CONFLICTING", "DIRTY"}
_CONFLICTING_MERGEABLE_VALUES = {"CONFLICTING", "DIRTY"}
#: The admitted collaboration operation for issue labels, comments and state.
ISSUE_OPERATIONS = ("issues",)

# Provider metadata and archives are untrusted, including for private projects.
_ACTIONS_METADATA_BYTES = 2 * 1024 * 1024
_ACTIONS_ARCHIVE_BYTES = 32 * 1024 * 1024
_ACTIONS_EXPANDED_BYTES = 64 * 1024 * 1024
_ACTIONS_MEMBER_BYTES = 16 * 1024 * 1024
_ACTIONS_MAX_FILES = 256
_ACTIONS_MAX_RUNS = 100
_ACTIONS_MAX_ARTIFACTS = 32
_ACTIONS_JOB_LOG_BYTES = 4 * 1024 * 1024
_ACTIONS_MAX_FAILED_JOBS = 32
_ACTIONS_FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}


class _ActionsEvidenceGap(ValueError):
    """Safe diagnostic code; never includes credentials or signed URLs."""


def _actions_digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _positive_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _ActionsEvidenceGap("invalid_provider_identity")
    return value


def _actions_validate_input(
    repository: str, pr_number: int | None, head_sha: str, *, allow_no_pr: bool = False,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or any(part in {".", ".."} for part in repository.split("/")):
        raise ValueError("A repository owner/name is required")
    if pr_number is not None or not allow_no_pr:
        _positive_id(pr_number)
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head_sha):
        raise ValueError("An exact commit SHA is required")


def _actions_dispatch_receipt(
    receipt: Mapping[str, Any], repository: str, head_sha: str,
) -> dict[str, Any]:
    """Validate the existing dispatch owner's exact observation identity.

    This is an evidence read only, not dispatch authority or a test verdict.
    The verifier still interprets actual bytes against the candidate and scope.
    """
    required = {
        "repository", "runId", "runAttempt", "workflowId", "workflowPath",
        "dispatchRef", "workflowHeadSha", "candidateSha", "correlationKey", "runDisplayTitle",
    }
    if (
        not isinstance(receipt, Mapping) or set(receipt) != required
        or receipt["repository"] != repository or receipt["candidateSha"] != head_sha
        or any(not isinstance(receipt[key], str) or not receipt[key] or len(receipt[key]) > 512
               for key in required - {"runId", "runAttempt", "workflowId"})
        or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", receipt["workflowHeadSha"])
        or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", receipt["workflowPath"])
        or not receipt["dispatchRef"].startswith("refs/heads/")
        or receipt["correlationKey"] not in receipt["runDisplayTitle"]
    ):
        raise ValueError("Dispatched evidence needs an exact, candidate-bound workflow run receipt")
    for key in ("runId", "runAttempt", "workflowId"):
        _positive_id(receipt[key])
    return dict(receipt)


async def _actions_response_bytes(response: httpx.Response, limit: int) -> bytes:
    length = response.headers.get("Content-Length")
    if length and (not length.isdecimal() or int(length) > limit):
        raise _ActionsEvidenceGap("response_size_limit")
    chunks, size = [], 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > limit:
            raise _ActionsEvidenceGap("response_size_limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def _actions_json(client: httpx.AsyncClient, url: str, headers: dict[str, str], **kwargs: Any) -> dict[str, Any]:
    async with client.stream("GET", url, headers=headers, follow_redirects=False, **kwargs) as response:
        response.raise_for_status()
        value = json.loads(await _actions_response_bytes(response, _ACTIONS_METADATA_BYTES))
    if not isinstance(value, dict):
        raise _ActionsEvidenceGap("malformed_provider_metadata")
    return value


async def _actions_download(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], *,
    limit: int = _ACTIONS_ARCHIVE_BYTES, media_type: str = "application/zip",
) -> bytes:
    # Only the constructed GitHub REST endpoint is authenticated. Never use an
    # artifact-supplied archive_download_url, and never forward its token/cookies.
    async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
        if response.status_code == 200:
            return await _actions_response_bytes(response, limit)
        if response.status_code != 302:
            response.raise_for_status()
            raise _ActionsEvidenceGap("unexpected_archive_response")
        location = response.headers.get("Location", "")
    target = urlsplit(location)
    host = (target.hostname or "").lower()
    if (
        target.scheme != "https" or target.username or target.password
        or target.port not in (None, 443) or target.fragment
        or not (
            host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))
            or host == "objects.githubusercontent.com"
        )
    ):
        raise _ActionsEvidenceGap("untrusted_archive_redirect")
    # A separate client has neither API authorization nor the API cookie jar.
    async with (
        httpx.AsyncClient(timeout=client.timeout, follow_redirects=False) as download,
        download.stream("GET", location, headers={"Accept": media_type}) as response,
    ):
        response.raise_for_status()
        return await _actions_response_bytes(response, limit)


def _actions_extract(payload: bytes) -> list[dict[str, Any]]:
    """Read safe regular members in memory, with no filesystem extraction."""
    result: list[dict[str, Any]] = []
    total, names = 0, set()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        entries = archive.infolist()
        if len(entries) > _ACTIONS_MAX_FILES:
            raise _ActionsEvidenceGap("archive_file_count_limit")
        for entry in entries:
            path = entry.filename
            parts = path.rstrip("/").split("/")
            mode = entry.external_attr >> 16
            if (
                not path or len(path.encode()) > 1024 or path.startswith("/")
                or "\\" in path or ":" in path or "\x00" in path or entry.orig_filename != path
                or any(part in ("", ".", "..") for part in parts)
                or path in names or entry.flag_bits & 1
                or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
            ):
                raise _ActionsEvidenceGap("unsafe_archive_member")
            names.add(path)
            if entry.is_dir():
                continue
            total += entry.file_size
            if (
                entry.file_size > _ACTIONS_MEMBER_BYTES or total > _ACTIONS_EXPANDED_BYTES
                or entry.file_size > max(entry.compress_size, 1) * 200
            ):
                raise _ActionsEvidenceGap("archive_expansion_limit")
            with archive.open(entry) as member:
                body = member.read(_ACTIONS_MEMBER_BYTES + 1)
            if len(body) != entry.file_size or len(body) > _ACTIONS_MEMBER_BYTES:
                raise _ActionsEvidenceGap("archive_member_size_mismatch")
            result.append({"path": path, "sizeBytes": len(body),
                           "sha256": hashlib.sha256(body).hexdigest(), "payload": body})
    if not result:
        raise _ActionsEvidenceGap("empty_artifact_archive")
    return result


async def _actions_job_diagnostics(
    client: httpx.AsyncClient, root: str, headers: dict[str, str], *,
    run_id: int, attempt: int, head_sha: str, started: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect failed-job facts and bytes, never classify their implementation cause.

    Job listing is pinned to the specific run attempt. API-supplied URL fields
    are identity checks only; every authenticated request is constructed here.
    Optional check annotations use already admitted credentials, with no scope
    expansion if the token lacks checks:read.
    """
    files, gaps = [], []
    listing = await _actions_json(client, f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs", headers, params={"per_page": 100})
    jobs = listing.get("jobs")
    if not isinstance(jobs, list) or listing.get("total_count") != len(jobs) or len(jobs) > 100:
        raise _ActionsEvidenceGap("job_inventory_incomplete")
    seen, failed_count = set(), 0
    for job in jobs:
        if not isinstance(job, dict):
            raise _ActionsEvidenceGap("malformed_job_metadata")
        job_id = _positive_id(job.get("id"))
        job_started = _parse_github_timestamp(job.get("started_at"))
        if (
            job_id in seen or job.get("run_id") != run_id or job.get("head_sha") != head_sha
            or (job.get("run_attempt") is not None and job.get("run_attempt") != attempt)
            or job.get("run_url") != f"{root}/actions/runs/{run_id}"
            or job.get("url") != f"{root}/actions/jobs/{job_id}"
        ):
            raise _ActionsEvidenceGap("job_run_identity_mismatch")
        seen.add(job_id)
        if job.get("status") != "completed" or job.get("conclusion") not in _ACTIONS_FAILED_CONCLUSIONS:
            continue
        if (job.get("started_at") is not None and job_started is None) or (job_started is not None and job_started < started):
            raise _ActionsEvidenceGap("job_attempt_identity_mismatch")
        failed_count += 1
        if failed_count > _ACTIONS_MAX_FAILED_JOBS:
            raise _ActionsEvidenceGap("failed_job_count_limit")
        identity = {"runId": run_id, "runAttempt": attempt, "jobId": job_id, "headSha": head_sha}
        # Strip cosmetic URLs before hashing. Captured execution steps, messages,
        # annotations and log bytes are stable evidence, not aggregate acceptance.
        details = {"job": {key: job[key] for key in (
            "id", "run_id", "run_attempt", "head_sha", "name", "status", "conclusion",
            "started_at", "completed_at", "steps", "labels", "runner_id", "runner_name",
            "runner_group_id", "runner_group_name",
        ) if key in job}, "annotations": []}
        check_url = str(job.get("check_run_url") or "")
        match = re.fullmatch(re.escape(root) + r"/check-runs/([1-9][0-9]*)", check_url)
        if check_url and match is None:
            raise _ActionsEvidenceGap("job_check_identity_mismatch")
        if match:
            check_id = int(match[1])
            try:
                check = await _actions_json(client, f"{root}/check-runs/{check_id}", headers)
                if check.get("id") != check_id or check.get("head_sha") != head_sha:
                    raise _ActionsEvidenceGap("job_check_identity_mismatch")
                details["check"] = {key: check[key] for key in ("id", "head_sha", "status", "conclusion") if key in check}
                output = check.get("output") or {}
                if not isinstance(output, dict):
                    raise _ActionsEvidenceGap("malformed_job_check_output")
                details["check"]["output"] = {key: output[key] for key in ("title", "summary", "text", "annotations_count") if key in output}
                async with client.stream("GET", f"{root}/check-runs/{check_id}/annotations", headers=headers, params={"per_page": 100}, follow_redirects=False) as response:
                    response.raise_for_status()
                    annotations = json.loads(await _actions_response_bytes(response, _ACTIONS_METADATA_BYTES))
                    if not isinstance(annotations, list) or len(annotations) > 100 or any(not isinstance(row, dict) for row in annotations):
                        raise _ActionsEvidenceGap("malformed_job_annotations")
                    details["annotations"] = annotations
                    if 'rel="next"' in response.headers.get("Link", ""):
                        gaps.append({"code": "job_annotations_incomplete", **identity})
            except httpx.HTTPStatusError as exc:
                gaps.append({"code": f"job_annotations_http_{exc.response.status_code}", **identity})
            except httpx.TransportError:
                gaps.append({"code": "job_annotations_transport_unavailable", **identity})
        # Attempt log retrieval even when optional annotations are unavailable.
        try:
            logs = b""
            if job_started is not None:
                logs = await _actions_download(client, f"{root}/actions/jobs/{job_id}/logs", headers,
                    limit=_ACTIONS_JOB_LOG_BYTES, media_type="text/plain")
            if logs:
                files.append({**identity, "sourceType": "job-log", "path": f"jobs/{job_id}/logs.txt",
                    "payload": logs, "sizeBytes": len(logs), "sha256": hashlib.sha256(logs).hexdigest()})
            else:
                gaps.append({"code": "job_not_started" if job_started is None else "job_logs_empty", **identity})
        except httpx.HTTPStatusError as exc:
            gaps.append({"code": f"job_logs_http_{exc.response.status_code}", **identity})
        except httpx.TransportError:
            gaps.append({"code": "job_logs_transport_unavailable", **identity})
        body = json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        if len(body) > _ACTIONS_MEMBER_BYTES:
            raise _ActionsEvidenceGap("job_diagnostics_size_limit")
        files.append({**identity, "sourceType": "job-diagnostics", "path": f"jobs/{job_id}/details.json",
            "payload": body, "sizeBytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
        if sum(item["sizeBytes"] for item in files) > _ACTIONS_EXPANDED_BYTES:
            raise _ActionsEvidenceGap("job_diagnostics_size_limit")
    if not files:
        gaps.append({"code": "failed_job_diagnostics_unavailable", "runId": run_id, "runAttempt": attempt})
    return files, gaps


def _parse_github_timestamp(value: Any) -> datetime | None:
    candidate = str(value or "").strip()
    if not candidate:
        return None
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalized_comment_body(value: Any) -> str:
    return " ".join(str(value or "").strip().split()).rstrip(".").strip().lower()


def _pull_request_has_merge_conflicts(pr_data: Mapping[str, Any]) -> bool:
    mergeable_state = str(pr_data.get("mergeable_state") or "").strip().lower()
    merge_state_status = str(
        pr_data.get("mergeStateStatus") or pr_data.get("merge_state_status") or ""
    ).strip().upper()
    mergeable = pr_data.get("mergeable")

    if mergeable_state in _CONFLICTING_MERGEABLE_STATES:
        return True
    if merge_state_status in _CONFLICTING_MERGE_STATE_STATUSES:
        return True
    if mergeable is False:
        return True
    if (
        isinstance(mergeable, str)
        and mergeable.strip().upper() in _CONFLICTING_MERGEABLE_VALUES
    ):
        return True
    return False


class GitHubService:
    """Thin wrapper around the GitHub REST API for pull-request operations.

    A claim-scoped instance acts for the workflow named by its durable receipt.
    Repository tools use an explicit token when given, or the connection
    recorded for those tools in the workflow plan. Deployment jobs and
    older plans use the default connection. Issue helpers require ``issues``.

    Repository readers (:meth:`read_pull_request`,
    :meth:`read_repository_target`, :meth:`commit_is_ancestor`) use only the
    connection admitted for the work (MoonLadderStudios/MoonMind#4010): a
    recorded authority of ``admitted_workflow_id``, else a supplied
    ``connection`` (per call, or ``connection`` here), else the default
    connection. A selection or credential that fails raises; no ambient token
    is substituted. Pull-request operations given ``admitted_workflow_id``
    (merge, base update, readiness, review request, selector) use the same
    connection for their operation and report it unavailable on failure.
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        connection: Any | None = None,
        claim_owner: str | None = None,
    ) -> None:
        self._timeout = timeout
        self._connection = connection
        self._claim_owner = claim_owner

    async def read_actions_evidence(
        self,
        repository: str,
        pr_number: int | None,
        head_sha: str,
        *,
        admitted_workflow_id: str,
        workflow_identities: Sequence[str | int] = (),
        artifact_names: Sequence[str] = (),
        verify_candidate_only: bool = False,
        pull_request_url: str = "",
        dispatch_receipt: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Collect bounded actual evidence for one admitted PR revision.

        ``ready`` describes retrieval, never acceptance. Omitted selectors discover
        the exact-head inventory. Explicit selectors are required source-map
        constraints. Rerun artifacts must be created within the current attempt;
        no historic same-name archive is substituted for a missing current one.
        REST routes follow GitHub's workflow-runs and artifacts API contracts.
        No Actions permissions are granted or requested by this reader.
        A supplied ``pull_request_url`` must be the PR the admitted connection
        serves, so a URL from another host never selects this connection's PR.
        """
        dispatch = (
            _actions_dispatch_receipt(dispatch_receipt, repository, head_sha)
            if dispatch_receipt is not None else None
        )
        _actions_validate_input(repository, pr_number, head_sha, allow_no_pr=dispatch is not None)
        if dispatch and (not artifact_names or (pr_number is None and pull_request_url)):
            raise ValueError("Dispatched evidence requires named artifacts and a consistent candidate")
        run_head_sha = dispatch["workflowHeadSha"] if dispatch else head_sha
        if not str(admitted_workflow_id or "").strip():
            raise ValueError("An admitted workflow is required for evidence collection")
        if isinstance(workflow_identities, (str, bytes)) or isinstance(artifact_names, (str, bytes)):
            raise TypeError("Evidence selectors must be lists")
        if len(workflow_identities) > 32 or len(artifact_names) > 32:
            raise ValueError("Evidence selector limit exceeded")
        workflows = {str(value) for value in workflow_identities}
        names = set(artifact_names)
        if any(not isinstance(value, str) or not value or len(value) > 256 for value in names):
            raise ValueError("Invalid artifact name")
        result: dict[str, Any] = {
            "status": "unavailable", "repository": repository, "prNumber": pr_number,
            "headSha": head_sha, "runIds": [], "runs": [], "files": [], "gaps": [],
            "retryable": True, "evidenceSetDigest": None, "semanticDigest": None, "excludedArtifacts": [],
            "collectionComplete": False, "pendingRunIds": [],
        }
        if dispatch:
            result["dispatchReceipt"] = dispatch
        phase = "admitted_repository_read"
        try:
            api_base, headers = await self._repository_reader(repository, None, admitted_workflow_id)
            root = f"{api_base.rstrip('/')}/repos/{repository}"
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                async def read_pr() -> dict[str, Any]:
                    if pr_number is None:
                        # A merged candidate needs no new source PR. The exact
                        # candidate commit and repository still bind this read.
                        repo = await _actions_json(client, root, headers)
                        if str(repo.get("full_name") or "").casefold() != repository.casefold():
                            raise _ActionsEvidenceGap("candidate_repository_identity_mismatch")
                        result["observedHeadSha"] = head_sha
                        return {"base": {"repo": repo}, "head": {"repo": repo}}
                    pr = await _actions_json(client, f"{root}/pulls/{pr_number}", headers)
                    if (
                        pr.get("number") != pr_number
                        or str(((pr.get("base") or {}).get("repo") or {}).get("full_name", "")).lower() != repository.lower()
                        or (
                            pull_request_url
                            and str(pr.get("html_url") or "").rstrip("/").casefold()
                            != pull_request_url.rstrip("/").casefold()
                        )
                    ):
                        raise _ActionsEvidenceGap("pull_request_identity_mismatch")
                    result["observedHeadSha"] = (pr.get("head") or {}).get("sha")
                    result["observedBaseRef"] = (pr.get("base") or {}).get("ref")
                    if result["observedHeadSha"] != head_sha:
                        result["files"] = []
                        raise _ActionsEvidenceGap("pull_request_head_moved")
                    result.update(pullRequestOpen=pr.get("state") == "open", draft=pr.get("draft") is True)
                    return pr

                phase = "candidate_read"
                pr = await read_pr()
                commit = await _actions_json(client, f"{root}/commits/{head_sha}", headers)
                tree = ((commit.get("commit") or {}).get("tree") or {}).get("sha")
                if commit.get("sha") != head_sha or not isinstance(tree, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
                    raise _ActionsEvidenceGap("candidate_tree_identity_mismatch")
                result["subject"] = {"repository": repository, "revision": head_sha, "contentDigest": f"git-tree:{tree}"}
                if verify_candidate_only:
                    await read_pr()
                    result.update(status="ready", retryable=False, collectionComplete=True)
                    return result
                repo_id = _positive_id(((pr.get("base") or {}).get("repo") or {}).get("id"))
                head_repo_id = repo_id if dispatch else _positive_id(((pr.get("head") or {}).get("repo") or {}).get("id"))
                phase = "workflow_runs_read"
                if dispatch:
                    # Workflow revision A runs against requested candidate B.
                    # Never search for a candidate-head run or a same-name job.
                    runs = [await _actions_json(client, f"{root}/actions/runs/{dispatch['runId']}", headers)]
                else:
                    listing = await _actions_json(client, f"{root}/actions/runs", headers,
                        params={"head_sha": head_sha, "per_page": _ACTIONS_MAX_RUNS})
                    runs = listing.get("workflow_runs")
                    if not isinstance(runs, list) or listing.get("total_count") != len(runs) or len(runs) > _ACTIONS_MAX_RUNS:
                        raise _ActionsEvidenceGap("workflow_run_inventory_incomplete")
                seen_workflows, seen_names, seen_runs = set(), set(), set()
                archive_count, expanded_bytes, file_count = 0, 0, 0
                pending = False

                def validate_run(run: dict[str, Any], run_id: int | None = None, attempt: int | None = None) -> None:
                    if (
                        run.get("head_sha") != run_head_sha
                        or str((run.get("repository") or {}).get("full_name", "")).lower() != repository.lower()
                        or (run.get("repository") or {}).get("id") != repo_id
                        or (run.get("head_repository") or {}).get("id") != head_repo_id
                        or (run_id is not None and run.get("id") != run_id)
                        or (attempt is not None and run.get("run_attempt") != attempt)
                    ):
                        raise _ActionsEvidenceGap("workflow_run_identity_mismatch")
                    if dispatch and (
                        run.get("id") != dispatch["runId"]
                        or run.get("run_attempt") != dispatch["runAttempt"]
                        or run.get("workflow_id") != dispatch["workflowId"]
                        or str(run.get("path") or "").split("@", 1)[0] != dispatch["workflowPath"]
                        or run.get("event") != "workflow_dispatch"
                        or run.get("head_branch") != dispatch["dispatchRef"].removeprefix("refs/heads/")
                        or run.get("display_title") != dispatch["runDisplayTitle"]
                    ):
                        raise _ActionsEvidenceGap("dispatched_run_identity_mismatch")

                for listed_run in runs:
                    if not isinstance(listed_run, dict):
                        raise _ActionsEvidenceGap("malformed_workflow_run")
                    validate_run(listed_run)
                    workflow_id = _positive_id(listed_run.get("workflow_id"))
                    path = str(listed_run.get("path") or "").split("@", 1)[0]
                    identities = {str(workflow_id), path}
                    if workflows and not workflows.intersection(identities):
                        continue
                    seen_workflows.update(identities)
                    run_id = _positive_id(listed_run.get("id"))
                    if run_id in seen_runs:
                        raise _ActionsEvidenceGap("duplicate_workflow_run")
                    seen_runs.add(run_id)
                    run = await _actions_json(client, f"{root}/actions/runs/{run_id}", headers)
                    validate_run(run, run_id)
                    attempt = _positive_id(run.get("run_attempt"))
                    if run.get("workflow_id") != workflow_id:
                        raise _ActionsEvidenceGap("workflow_identity_changed")
                    inventory = {"runId": run_id, "runAttempt": attempt, "workflowId": workflow_id,
                        "workflowPath": path, "status": run.get("status"), "conclusion": run.get("conclusion")}
                    result["runs"].append(inventory)
                    result["runIds"].append(run_id)
                    if run.get("status") != "completed":
                        pending = True
                        result["pendingRunIds"].append(run_id)
                        continue
                    # The attempt endpoint supplies the current rerun's start time,
                    # rather than trusting the original run's timestamp.
                    attempt_run = await _actions_json(client, f"{root}/actions/runs/{run_id}/attempts/{attempt}", headers)
                    validate_run(attempt_run, run_id, attempt)
                    started = _parse_github_timestamp(attempt_run.get("run_started_at"))
                    if started is None:
                        raise _ActionsEvidenceGap("workflow_attempt_start_unavailable")
                    run_files = []
                    if run.get("conclusion") in _ACTIONS_FAILED_CONCLUSIONS:
                        phase = "job_diagnostics_read"
                        try:
                            diagnostic_files, diagnostic_gaps = await _actions_job_diagnostics(
                                client, root, headers, run_id=run_id, attempt=attempt,
                                head_sha=run_head_sha, started=started,
                            )
                            run_files.extend({**item, "workflowId": workflow_id, "workflowPath": path} for item in diagnostic_files)
                            result["gaps"].extend(diagnostic_gaps)
                            expanded_bytes += sum(item["sizeBytes"] for item in diagnostic_files)
                            file_count += len(diagnostic_files)
                            if expanded_bytes > _ACTIONS_EXPANDED_BYTES or file_count > _ACTIONS_MAX_FILES:
                                raise _ActionsEvidenceGap("evidence_collection_size_limit")
                        except httpx.HTTPError as exc:
                            code = f"job_diagnostics_http_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else "job_diagnostics_transport_unavailable"
                            result["gaps"].append({"code": code, "runId": run_id, "runAttempt": attempt})
                    phase = "artifact_inventory_read"
                    try:
                        artifacts = await _actions_json(client, f"{root}/actions/runs/{run_id}/artifacts", headers,
                            params={"per_page": 100})
                    except httpx.HTTPError as exc:
                        code = f"artifact_inventory_http_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else "artifact_inventory_transport_unavailable"
                        result["gaps"].append({"code": code, "runId": run_id, "runAttempt": attempt})
                        artifacts = {"artifacts": [], "total_count": 0}
                    items = artifacts.get("artifacts")
                    if not isinstance(items, list) or artifacts.get("total_count") != len(items) or len(items) > 100:
                        raise _ActionsEvidenceGap("artifact_inventory_incomplete")
                    for artifact in items:
                        if not isinstance(artifact, dict):
                            raise _ActionsEvidenceGap("malformed_artifact_metadata")
                        name = artifact.get("name")
                        if names and name not in names:
                            continue
                        artifact_id = _positive_id(artifact.get("id"))
                        identity = artifact.get("workflow_run") or {}
                        created = _parse_github_timestamp(artifact.get("created_at"))
                        if (
                            not isinstance(name, str) or not name or len(name) > 256
                            or identity.get("id") != run_id or identity.get("head_sha") != run_head_sha
                            or identity.get("repository_id") != repo_id
                            or identity.get("head_repository_id") != head_repo_id
                            or (identity.get("run_attempt") is not None and identity.get("run_attempt") != attempt)
                        ):
                            raise _ActionsEvidenceGap("artifact_run_identity_mismatch")
                        if created is None or created < started:
                            result["excludedArtifacts"].append({"code": "stale_artifact_attempt", "runId": run_id, "artifactId": artifact_id})
                            continue
                        if artifact.get("expired") is not False:
                            result["gaps"].append({"code": "artifact_expired", "runId": run_id, "artifactId": artifact_id})
                            continue
                        archive_count += 1
                        if archive_count > _ACTIONS_MAX_ARTIFACTS:
                            raise _ActionsEvidenceGap("artifact_count_limit")
                        size = artifact.get("size_in_bytes")
                        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > _ACTIONS_ARCHIVE_BYTES:
                            raise _ActionsEvidenceGap("archive_size_limit")
                        phase = "artifact_bytes_read"
                        try:
                            body = await _actions_download(client, f"{root}/actions/artifacts/{artifact_id}/zip", headers)
                        except httpx.HTTPStatusError as exc:
                            result["gaps"].append({"code": f"artifact_http_{exc.response.status_code}", "runId": run_id, "artifactId": artifact_id})
                            continue
                        archive_digest = "sha256:" + hashlib.sha256(body).hexdigest()
                        if artifact.get("digest") and artifact["digest"] != archive_digest:
                            raise _ActionsEvidenceGap("artifact_digest_mismatch")
                        extracted = _actions_extract(body)
                        expanded_bytes += sum(item["sizeBytes"] for item in extracted)
                        file_count += len(extracted)
                        if expanded_bytes > _ACTIONS_EXPANDED_BYTES or file_count > _ACTIONS_MAX_FILES:
                            raise _ActionsEvidenceGap("evidence_collection_size_limit")
                        for item in extracted:
                            run_files.append({**item, "runId": run_id, "runAttempt": attempt,
                                "workflowId": workflow_id, "workflowPath": path,
                                "artifactId": artifact_id, "artifactName": name, "archiveDigest": archive_digest})
                        seen_names.add(name)
                    # A concurrent rerun invalidates all files just read for that run.
                    phase = "workflow_attempt_recheck"
                    current = await _actions_json(client, f"{root}/actions/runs/{run_id}", headers)
                    validate_run(current, run_id, attempt)
                    if current.get("status") != "completed":
                        raise _ActionsEvidenceGap("workflow_attempt_changed")
                    result["files"].extend(run_files)
                for missing in sorted(workflows - seen_workflows):
                    result["gaps"].append({"code": "required_workflow_missing", "workflowIdentity": missing})
                for missing in sorted(names - seen_names):
                    result["gaps"].append({"code": "required_artifact_missing", "artifactName": missing})
                phase = "candidate_recheck"
                await read_pr()
                if dispatch and pr_number is None:
                    checked_commit = await _actions_json(client, f"{root}/commits/{head_sha}", headers)
                    if (checked_commit.get("sha") != head_sha
                        or ((checked_commit.get("commit") or {}).get("tree") or {}).get("sha") != tree):
                        raise _ActionsEvidenceGap("candidate_tree_identity_mismatch")
                if not result["files"] and not pending:
                    result["gaps"].append({"code": "artifact_bytes_unavailable"})
                # An unrelated pending/expired diagnostic cannot invent a new
                # acceptance prerequisite. The source-owning verifier receives
                # usable bytes AND precise gaps, and alone decides sufficiency.
                result["collectionComplete"] = not pending and not result["gaps"]
                result["status"] = "ready" if result["files"] else ("pending" if pending else "unavailable")
                result["retryable"] = not result["collectionComplete"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
            # No bytes leave this method without the final exact-head read.
            result["files"] = []
            code = str(exc) if isinstance(exc, _ActionsEvidenceGap) else (
                f"github_http_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else f"{phase}_unavailable"
            )
            result["gaps"].append({"code": code})
        if result["files"]:
            identities = sorted(({key: value for key, value in item.items() if key != "payload"} for item in result["files"]),
                key=lambda item: (item["runId"], item["runAttempt"], item.get("sourceType", "artifact"), item.get("artifactId", item.get("jobId", 0)), item["path"]))
            result["semanticDigest"] = _actions_digest({"repository": repository, "headSha": head_sha, "files": identities,
                **({"dispatchReceipt": dispatch} if dispatch else {})})
            result["evidenceSetDigest"] = result["semanticDigest"]
        return result

    async def mark_automation_draft_ready(
        self, repository: str, pr_number: int, head_sha: str, *, admitted_workflow_id: str, observe_only: bool = False,
        base_ref: str | None = None,
    ) -> dict[str, Any]:
        """Release an accepted workflow-owned draft without clearing later holds.

        The owning Activity validates acceptance and creation ownership. A later
        conversion to draft is a hold, even on a PR this workflow created. Only
        reads retry after uncertain mutations; GitHub has no conditional ready
        mutation, so a racing hold is restored once and reconciled by read-back.
        """
        _actions_validate_input(repository, pr_number, head_sha)
        if not str(admitted_workflow_id or "").strip():
            raise ValueError("An admitted workflow is required for ready-for-review")
        result: dict[str, Any] = {"ready": False, "status": "unavailable", "headSha": head_sha, "retryable": True}
        ready_attempted = False
        try:
            api_base, headers = await self._repository_reader(repository, None, admitted_workflow_id, operation="merge_request")
            root = api_base.rstrip("/")
            graphql_url = root.removesuffix("/api/v3") + "/api/graphql" if root.endswith("/api/v3") else root + "/graphql"
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                async def read(*, require_head: bool = True) -> dict[str, Any]:
                    pr = await _actions_json(client, f"{root}/repos/{repository}/pulls/{pr_number}", headers)
                    result["observedHeadSha"] = (pr.get("head") or {}).get("sha")
                    result["observedBaseRef"] = (pr.get("base") or {}).get("ref")
                    # The acceptance was verified against this base; a retarget
                    # changes what it means, like a moved head.
                    if (pr.get("number") != pr_number
                        or str(((pr.get("base") or {}).get("repo") or {}).get("full_name") or "").lower() != repository.lower()
                        or (require_head and (result["observedHeadSha"] != head_sha
                            or (base_ref and result["observedBaseRef"] != base_ref)))
                        or pr.get("state") != "open"):
                        raise _ActionsEvidenceGap("pull_request_identity_or_state_changed")
                    return pr

                async def check_draft_history(node_id: str) -> None:
                    query = "query($id: ID!) { node(id: $id) { ... on PullRequest { id timelineItems(last: 1, itemTypes: [CONVERT_TO_DRAFT_EVENT]) { nodes { ... on ConvertToDraftEvent { createdAt } } } } } }"
                    async with client.stream("POST", graphql_url, headers=headers,
                        json={"query": query, "variables": {"id": node_id}}) as response:
                        response.raise_for_status()
                        outcome = json.loads(await _actions_response_bytes(response, _ACTIONS_METADATA_BYTES))
                    data = outcome.get("data") if isinstance(outcome, Mapping) else None
                    node = data.get("node") if isinstance(data, Mapping) else None
                    timeline = node.get("timelineItems") if isinstance(node, Mapping) else None
                    events = timeline.get("nodes") if isinstance(timeline, Mapping) else None
                    if (not isinstance(outcome, Mapping) or outcome.get("errors")
                        or not isinstance(node, Mapping) or node.get("id") != node_id
                        or not isinstance(events, list) or len(events) > 1
                        or any(not isinstance(event, Mapping) or _parse_github_timestamp(event.get("createdAt")) is None for event in events)):
                        raise _ActionsEvidenceGap("pull_request_draft_timeline_unavailable")
                    if events:
                        raise _ActionsEvidenceGap("pull_request_redrafted_hold")

                async def reconcile_read(operation):
                    for attempt in range(3):
                        try:
                            return await operation()
                        except (httpx.HTTPError, ValueError) as exc:
                            if isinstance(exc, _ActionsEvidenceGap) and str(exc) != "pull_request_draft_timeline_unavailable":
                                raise
                            if attempt == 2:
                                raise
                    return None

                pr = await read()
                result["draft"] = pr.get("draft")
                if observe_only:
                    node_id = pr.get("node_id")
                    if not isinstance(node_id, str) or not node_id:
                        raise _ActionsEvidenceGap("pull_request_draft_identity_unavailable")
                    await reconcile_read(lambda: check_draft_history(node_id))
                    ready = pr.get("draft") is False
                    return {**result, "ready": ready,
                        "status": "ready" if ready else "unavailable",
                        "retryable": False, "reconciliationRequired": not ready}
                if pr.get("draft") is not False:
                    node_id = pr.get("node_id")
                    if pr.get("draft") is not True or not isinstance(node_id, str) or not node_id:
                        raise _ActionsEvidenceGap("pull_request_draft_identity_unavailable")
                    await reconcile_read(lambda: check_draft_history(node_id))
                    mutation = "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { isDraft } } }"
                    ready_attempted = True
                    try:
                        async with client.stream("POST", graphql_url, headers=headers,
                            json={"query": mutation, "variables": {"id": node_id}}) as response:
                            response.raise_for_status()
                            outcome = json.loads(await _actions_response_bytes(response, _ACTIONS_METADATA_BYTES))
                        if not isinstance(outcome, Mapping) or outcome.get("errors"):
                            result["reasonCode"] = "github_ready_mutation_rejected"
                    except (httpx.HTTPError, ValueError):
                        result["reasonCode"] = "github_ready_mutation_unconfirmed"
                    # Head or base movement does not erase a racing draft hold. Reconcile
                    # this same PR first, then report its changed candidate.
                    pr = await reconcile_read(lambda: read(require_head=False))
                    try:
                        await reconcile_read(lambda: check_draft_history(node_id))
                    except _ActionsEvidenceGap as exc:
                        if str(exc) != "pull_request_redrafted_hold":
                            raise
                        restored = pr.get("draft") is True
                        if not restored:
                            restore = "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { isDraft } } }"
                            try:
                                async with client.stream("POST", graphql_url, headers=headers,
                                    json={"query": restore, "variables": {"id": node_id}}) as response:
                                    response.raise_for_status()
                            except httpx.HTTPError:
                                # The restore may have succeeded despite a lost
                                # response; the read below confirms its outcome.
                                pass
                            pr = await reconcile_read(lambda: read(require_head=False))
                            restored = pr.get("draft") is True
                        return {**result, "status": "held" if restored else "unavailable",
                            "retryable": False, "reconciliationRequired": not restored,
                            "draft": pr.get("draft"), "draftHoldRestored": restored,
                            "reasonCode": ("pull_request_redrafted_hold" if restored
                                else "pull_request_redrafted_hold_restore_unconfirmed")}
                if result["observedHeadSha"] != head_sha or (base_ref and result["observedBaseRef"] != base_ref):
                    raise _ActionsEvidenceGap("pull_request_identity_or_state_changed")
                result["ready"] = pr.get("draft") is False
                result["draft"] = pr.get("draft")
                result["status"] = "ready" if result["ready"] else "unavailable"
                result["retryable"] = not result["ready"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            result["reasonCode"] = str(exc) if isinstance(exc, _ActionsEvidenceGap) else "github_ready_transition_unavailable"
            if result["reasonCode"] == "pull_request_redrafted_hold":
                result.update(status="held", retryable=False)
            elif ready_attempted or observe_only:
                result.update(retryable=False, reconciliationRequired=True)
        return result

    async def read_pull_request(
        self,
        repository: str,
        url: str,
        *,
        connection: Any | None = None,
        admitted_workflow_id: str = "",
    ) -> dict[str, Any]:
        """Read authoritative PR identity through the admitted repository reader.

        The URL's host must be the selected connection's endpoint, so a PR on
        one host is never validated with another host's repository facts.
        """
        from moonmind.auth.github_app_wiring import github_api_base_for

        match = re.fullmatch(
            r"https://([^/@\s]+)/([^/]+)/([^/]+)/pull/([1-9][0-9]*)/?", url
        )
        if not match or f"{match[2]}/{match[3]}".lower() != repository.lower():
            raise ValueError("Pull request URL does not identify the requested repository")
        api_base, headers = await self._repository_reader(
            repository, connection, admitted_workflow_id
        )
        if github_api_base_for(f"https://{match[1]}").rstrip("/") != api_base.rstrip("/"):
            raise ValueError(
                "Pull request URL host is not served by the selected repository "
                "connection"
            )
        pr_number = match[4]
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.get(
                f"{api_base}/repos/{repository}/pulls/{pr_number}",
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
        if (
            not isinstance(data, dict)
            or data.get("number") != int(pr_number)
            or str(((data.get("base") or {}).get("repo") or {}).get("full_name") or "").lower()
            != repository.lower()
        ):
            raise ValueError("Repository reader returned mismatched pull request identity")
        return data

    async def read_pull_request_verification_disclosure(
        self, repository: str, url: str, *, head_sha: str,
        admitted_workflow_id: str = "",
    ) -> str | None:
        """Return the exact-head section, empty for clearance, None for absence.

        The publisher hashes the disclosed section and binds it to its PR
        head. A missing, malformed or mismatched receipt does not clear a
        previously disclosed gap.
        """
        from moonmind.auth.github_app_wiring import github_api_base_for

        match = re.fullmatch(r"https://([^/@\s]+)/([^/]+)/([^/]+)/pull/([1-9][0-9]*)/?", url)
        if not match or f"{match[2]}/{match[3]}".casefold() != repository.casefold():
            raise ValueError("Verification disclosure URL does not match repository")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha):
            raise ValueError("Verification disclosure requires an exact head")
        api_base, headers = await self._repository_reader(
            repository, None, admitted_workflow_id
        )
        if github_api_base_for(f"https://{match[1]}").rstrip("/") != api_base.rstrip("/"):
            raise ValueError("Verification disclosure host does not match repository reader")
        prefix = f"<!-- moonmind:unverified:head={head_sha}:sha256="
        latest = None
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
            async def read_comments(page: int) -> tuple[list[dict], httpx.Response]:
                response = await client.get(
                    f"{api_base}/repos/{repository}/issues/{match[4]}/comments",
                    headers=headers, params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                comments = response.json()
                if (not isinstance(comments, list) or len(comments) > 100
                    or any(not isinstance(comment, Mapping) or not isinstance(comment.get("body"), str)
                           for comment in comments)):
                    raise ValueError("Malformed verification disclosure comment list")
                return comments, response

            first, response = await read_comments(1)
            last_url = response.links.get("last", {}).get("url")
            page = 1
            if last_url:
                hints = httpx.URL(last_url).params.get_list("page")
                if len(hints) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", hints[0]):
                    raise ValueError("Malformed verification disclosure pagination")
                page = int(hints[0])
            if response.links.get("next") and page == 1:
                raise ValueError("Missing verification disclosure last page")
            inspected_page = page
            for _ in range(5):
                inspected_page = page
                comments = first if page == 1 else (await read_comments(page))[0]
                latest = next((comment for comment in reversed(comments)
                               if comment["body"].startswith(prefix)), None)
                if latest is not None or page == 1:
                    break
                page -= 1
            if latest is None:
                if inspected_page != 1:
                    raise ValueError("Verification disclosure unavailable within recent history")
                return None

            # Use the same admitted operation authority that publishes the
            # disclosure, not the original PR author. A conflicting publisher
            # cannot be used as clearance; a changed credential needs review.
            publisher_headers, _ = await self._operation_headers(
                None, repo=repository, admitted_workflow_id=admitted_workflow_id,
                operation="review_request", action="identify verification disclosure publisher",
                api_base=api_base,
            )
            if publisher_headers is None:
                raise ValueError("Verification disclosure publisher unavailable")
            response = await client.get(f"{api_base}/user", headers=publisher_headers)
            if response.status_code == 403:
                publisher = await self._installation_bot_account(client, publisher_headers, api_base=api_base)
            else:
                response.raise_for_status()
                publisher = response.json()
            author = latest.get("user")
            if (not isinstance(publisher, Mapping) or not publisher.get("id")
                or not isinstance(author, Mapping) or author.get("id") != publisher["id"]):
                raise ValueError("Verification disclosure publisher does not match admitted authority")
            latest = latest["body"]
        marker, _, content = latest.partition(" -->\n")
        digest = marker.removeprefix(prefix)
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Malformed disclosure digest")
        heading = (
            f"## MoonMind verification disclosure for commit `{head_sha}`\n\n"
            "The latest MoonMind disclosure for this commit supersedes earlier "
            "disclosures for the same commit; earlier comments and the initial "
            "PR description remain historical.\n\n"
        )
        if not content.startswith(heading):
            raise ValueError("Malformed disclosure heading")
        section = content.removeprefix(heading)
        if section == "This verification report records no Unverified criteria.":
            section = ""
        if hashlib.sha256(section.encode("utf-8")).hexdigest() != digest:
            raise ValueError("Disclosure content does not match its digest")
        return section

    async def read_repository_target(
        self,
        repository: str,
        ref: str = "",
        *,
        connection: Any | None = None,
        admitted_workflow_id: str = "",
    ) -> dict[str, str]:
        """Read a completion branch through the repository's authorized reader.

        Omission resolves the remote default, never the current feature upstream.
        This supplies identity only; the portable verifier owns acceptance.
        """
        from urllib.parse import quote

        api_base, headers = await self._repository_reader(
            repository, connection, admitted_workflow_id
        )
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            if not ref:
                response = await client.get(f"{api_base}/repos/{repository}", headers=headers)
                response.raise_for_status()
                branch = response.json().get("default_branch")
                if not isinstance(branch, str) or not branch:
                    raise ValueError("Repository reader did not return a default branch")
                ref = f"refs/heads/{branch}"
            if not ref.startswith("refs/heads/") or not ref.removeprefix("refs/heads/"):
                raise ValueError("Completion target must be a refs/heads/ branch ref")
            response = await client.get(
                f"{api_base}/repos/{repository}/commits/{quote(ref, safe='')}",
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
            revision = data.get("sha")
            tree = (data.get("commit") or {}).get("tree", {}).get("sha")
            if not revision or not tree:
                raise ValueError("Repository target read returned incomplete commit/tree identity")
            return {"ref": ref, "revision": revision, "contentDigest": f"git-tree:{tree}"}

    async def commit_is_ancestor(
        self,
        repository: str,
        ancestor: str,
        descendant: str,
        *,
        connection: Any | None = None,
        admitted_workflow_id: str = "",
    ) -> bool:
        """Report whether ``descendant`` contains ``ancestor`` in its history."""

        api_base, headers = await self._repository_reader(
            repository, connection, admitted_workflow_id
        )
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.get(
                f"{api_base}/repos/{repository}/compare/{ancestor}...{descendant}",
                headers=headers,
            )
            response.raise_for_status()
            status = response.json().get("status")
        if status not in {"ahead", "identical", "behind", "diverged"}:
            raise ValueError("Repository reader returned an unknown comparison status")
        return status in {"ahead", "identical"}

    async def read_security_alerts(
        self, request: Any, *, admitted_workflow_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Import existing GitHub security alerts with the run's admitted connection.

        Acquisition asks for exactly ``security_read``; a denied or failed
        acquisition sends no request and reports every category unavailable,
        never another credential or zero alerts. Reads are GET only.
        """
        from moonmind.security.github_alerts import (
            collect_github_alerts,
            unavailable_alerts,
        )

        if not str(admitted_workflow_id or "").strip():
            raise ValueError("An admitted workflow is required for alert import")
        try:
            api_base, headers = await self._repository_reader(
                request.repository,
                None,
                admitted_workflow_id,
                operation="security_read",
            )
        except Exception as exc:
            return unavailable_alerts(
                request, "authorization_unavailable", error=type(exc).__name__
            )
        async with httpx.AsyncClient(
            timeout=self._timeout, follow_redirects=False
        ) as client:
            return await collect_github_alerts(
                client, api_base=api_base, headers=headers, request=request
            )

    async def read_change_control(self, request: Any, *, execution: Any):
        """Read a selected period using existing repository and artifact authority.

        No credential fallback or new repository operation is admitted here.
        Observed commit identities are evidence, never installation selections.
        """
        from moonmind.security.github_change_control import collect_period

        if not str(execution.execution.get("workflow_id") or "").strip():
            raise ValueError("An admitted workflow is required for period collection")
        return await collect_period(self, execution, request)

    async def _repository_reader(
        self,
        repository: str,
        connection: Any | None,
        admitted_workflow_id: str,
        *,
        operation: str = "read",
        expected_api_base: str | None = None,
    ) -> tuple[str, dict[str, str]]:
        """Read as a named workflow's owner, whoever asks; see `_admitted_reader`."""

        with acting_for_run(admitted_workflow_id):
            return await self._admitted_reader(
                repository,
                connection,
                admitted_workflow_id,
                operation=operation,
                expected_api_base=expected_api_base,
            )

    async def _admitted_reader(
        self,
        repository: str,
        connection: Any | None,
        admitted_workflow_id: str,
        *,
        operation: str,
        expected_api_base: str | None,
    ) -> tuple[str, dict[str, str]]:
        """Return the API base and headers of the connection admitted for work.

        Frozen plans use the existing Omnigent acquisition owner for their
        exact repository and operation. Historical selection reuses the
        launch selector, so a deleted, disabled, or
        unassigned connection fails there. A ``github_app`` connection issues
        through the bound acquirer for exactly ``operation``; any other
        connection reads only its own credential. An explicitly anonymous run
        reads with no credential and cannot mutate.
        """
        from moonmind.auth.github_app_wiring import github_api_base_for
        from moonmind.auth.github_credentials import (
            resolve_deployment_github_credential,
        )
        from moonmind.workflows.executions.repository_contract import (
            DEFAULT_GIT_CONNECTION_REF,
        )
        from moonmind.workflows.temporal.runtime import managed_api_key_resolve

        active = connection if connection is not None else self._connection
        if str(admitted_workflow_id or "").strip():
            active = None
        if active is None:
            connection_ref, anonymous = "", False
            if str(admitted_workflow_id or "").strip():
                frozen_base, acquired = (
                    await managed_api_key_resolve.acquire_admitted_repository_use(
                        admitted_workflow_id,
                        repository=repository,
                        operation=operation,
                        expected_api_base=expected_api_base,
                    )
                )
                if frozen_base is not None and acquired is None:
                    return frozen_base, {
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    }
                if frozen_base is not None:
                    try:
                        return frozen_base, self.headers_from_bound_credential(acquired)
                    finally:
                        acquired.credential.clear()
                connection_ref, anonymous = (
                    await managed_api_key_resolve.load_admitted_repository_access(
                        admitted_workflow_id
                    )
                )
            if anonymous:
                if operation != "read":
                    raise ValueError(
                        f"An anonymous run cannot {operation} {repository}"
                    )
                api_base = github_api_base_for()
                if expected_api_base is not None and api_base.rstrip(
                    "/"
                ) != expected_api_base.rstrip("/"):
                    raise ValueError(
                        f"The admitted repository connection does not serve {expected_api_base}"
                    )
                return api_base, {
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
            active = await managed_api_key_resolve.select_git_connection_for_launch(
                connection_ref or DEFAULT_GIT_CONNECTION_REF, repository=repository
            )
        if active is None:
            # The unrecorded default derives from the deployment's declared
            # credential; it grants reads, never an unrecorded mutation.
            if operation not in {"read", "security_read"}:
                raise ValueError(
                    f"No recorded repository connection grants {operation} {repository}"
                )
            # The unrecorded default derives from the deployment declaration.
            api_base = github_api_base_for()
            if expected_api_base is not None and api_base.rstrip(
                "/"
            ) != expected_api_base.rstrip("/"):
                raise ValueError(
                    f"The admitted repository connection does not serve {expected_api_base}"
                )
            # Selection yields it only for the operator's work.
            with acting_owner(OPERATOR_OWNER_ID):
                resolved = await resolve_deployment_github_credential(repo=repository)
        else:
            # Trust the destination before reading either kind of credential.
            api_base = github_api_base_for(
                str(getattr(active, "endpoint_ref", "") or "")
            )
            if expected_api_base is not None and api_base.rstrip(
                "/"
            ) != expected_api_base.rstrip("/"):
                raise ValueError(
                    f"The admitted repository connection does not serve {expected_api_base}"
                )
            if getattr(active.credential, "source", "") == "github_app":
                return api_base, await self.bound_app_headers_for_connection(
                    active, repository=repository, operations=(operation,)
                )
            selected = (
                await managed_api_key_resolve._resolve_github_access_for_connection(
                    active, repository=repository, required_operations=(operation,)
                )
            )
            resolved = selected.credential
            api_base = github_api_base_for(selected.connection.endpoint_ref)
        if not resolved.token:
            raise ValueError(resolved.safe_summary)
        return api_base, self._github_headers(resolved.token)

    async def _operation_headers(
        self,
        github_token: str | None,
        *,
        repo: str,
        admitted_workflow_id: str | None,
        operation: str,
        action: str,
        api_base: str = "https://api.github.com",
    ) -> tuple[dict[str, str] | None, str | None]:
        """Return headers for one pull-request operation, or why it is unavailable.

        ``admitted_workflow_id`` (``""`` names no recorded run: the default
        connection) routes the operation through :meth:`_repository_reader`,
        so it uses the same admitted connection as the work's reads and never
        an ambient token. ``None`` keeps the explicit-token resolution.
        """
        if admitted_workflow_id is None:
            token, resolution_error = await self.resolve_github_token(
                github_token, repo=repo, operations=(operation,)
            )
            if not token:
                return None, resolution_error or self._missing_auth_summary(action)
            return self._github_headers(token), None
        try:
            admitted_base, headers = await self._repository_reader(
                repo,
                None,
                admitted_workflow_id,
                operation=operation,
                expected_api_base=api_base,
            )
        except Exception as exc:
            from moonmind.utils.logging import redact_sensitive_text

            return None, (
                f"The admitted repository connection cannot {action} "
                f"({type(exc).__name__}: {redact_sensitive_text(str(exc))}); "
                "no other GitHub credential is used."
            )
        if admitted_base.rstrip("/") != api_base.rstrip("/"):
            return None, (
                f"The admitted repository connection does not serve {api_base}; "
                "no other GitHub credential is used."
            )
        return headers, None

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _missing_auth_summary(action: str) -> str:
        return (
            "GitHub auth is not configured; set GITHUB_TOKEN "
            f"or configure GITHUB_TOKEN_SECRET_REF / WORKFLOW_GITHUB_TOKEN_SECRET_REF to {action}."
        )

    @staticmethod
    def _secret_ref_resolution_summary() -> str:
        return (
            "GitHub token secret reference could not be resolved. "
            "Ensure GITHUB_TOKEN is set, or configure "
            "GITHUB_TOKEN_SECRET_REF / WORKFLOW_GITHUB_TOKEN_SECRET_REF; see logs for details."
        )

    @staticmethod
    def parse_github_pr_url(pr_url: str) -> tuple[str, str, str] | None:
        """Extract ``(owner, repo, pr_number)`` from a GitHub PR URL.

        Returns ``None`` when the URL does not match the expected format.
        """
        match = _GITHUB_PR_URL_RE.match(pr_url)
        if not match:
            return None
        return match.group(1), match.group(2), match.group(3)

    async def resolve_github_token(
        self,
        explicit_token: str | None = None,
        *,
        repo: str | None = None,
        operations: tuple[str, ...] = (),
    ) -> tuple[str, str | None]:
        """Resolve the GitHub token for one ``api.github.com`` operation.

        An explicit token stays explicit. Workflow repository tools use their
        frozen connection when the plan records one. Standalone jobs and
        historical plans use the deployment's default connection.
        """
        from moonmind.auth.github_credentials import resolve_github_credential
        from moonmind.workflows.temporal.runtime import managed_api_key_resolve

        if explicit_token is not None:
            resolved = await resolve_github_credential(explicit_token, repo=repo)
        else:
            if repo:
                bound = await managed_api_key_resolve.workflow_github_tool_token(
                    repo, operations, claim_owner=self._claim_owner
                )
                if bound is not None:
                    return bound
            # Work on an issue claim acts for the run that holds the claim.
            with acting_for_run((self._claim_owner or "").partition("/")[2]):
                resolved = await managed_api_key_resolve.resolve_default_github_connection_credential(
                    repo=repo,
                    required_operations=tuple(operations),
                    expected_api_base="https://api.github.com",
                )
        if resolved.token:
            return resolved.token, None
        return "", resolved.safe_summary

    @staticmethod
    def github_permission_profiles() -> dict[str, GitHubPermissionProfile]:
        return {
            "publish": GitHubPermissionProfile(
                profile_id="publish",
                required_permissions={
                    "Contents": "write",
                    "Pull requests": "write",
                },
                optional_permissions={
                    "Workflows": "write",
                    "Commit statuses": "read",
                    "Checks": "read",
                    "Issues": "read",
                },
            ),
            "readiness": GitHubPermissionProfile(
                profile_id="readiness",
                required_permissions={
                    "Pull requests": "read",
                    "Commit statuses": "read",
                    "Checks": "read",
                    "Issues": "read",
                },
                optional_permissions={},
            ),
            "full_pr_automation": GitHubPermissionProfile(
                profile_id="full_pr_automation",
                required_permissions={
                    "Contents": "write",
                    "Pull requests": "write",
                    "Commit statuses": "read",
                    "Checks": "read",
                    "Issues": "read",
                },
                optional_permissions={"Workflows": "write"},
            ),
        }

    @staticmethod
    def _github_headers(token: str) -> dict[str, str]:
        """Build the GitHub REST headers through the shared bound helper.

        Existing read/clone/hosting/publication HTTP consumes App-issued
        bound credentials through this same path (see
        :meth:`headers_from_bound_credential`): the wire shape is owned once
        by ``moonmind.auth.github_app.build_bound_http_headers`` so PAT and
        App tokens cannot drift into a parallel App-only implementation.
        """

        from moonmind.auth.github_app import build_bound_http_headers

        if not str(token or "").strip():
            # Preserve the historical empty-token shape for callers that
            # branch on the resolved flag separately; real tokens always go
            # through the shared bound helper below.
            return {
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer ",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        return build_bound_http_headers(str(token).strip().encode("utf-8"))

    @staticmethod
    def headers_from_bound_credential(acquired: Any) -> dict[str, str]:
        """Build headers from a bound acquisition without exposing material.

        Consumes ``AcquiredCredential`` (PAT or ``github_app``) through the
        trusted ``use_now`` boundary; the opaque token never leaves the
        boundary except inside the returned header mapping held by the
        server-held caller.
        """

        from moonmind.auth.github_app import build_bound_http_headers

        holder: dict[str, str] = {}

        def _build(raw: bytes) -> None:
            holder.update(build_bound_http_headers(raw))

        acquired.credential.use_now(_build)
        return dict(holder)

    async def bound_app_headers_for_connection(
        self,
        connection: Any,
        *,
        repository: str,
        operations: tuple[str, ...] = ("read",),
        revision_reader: Any | None = None,
    ) -> dict[str, str]:
        """Acquire bound App headers for one admitted server-side read (#4022).

        Production consumer of the bound-acquirer construction site: the
        installation token is issued via
        ``moonmind.auth.github_app_wiring.acquire_bound_headers_for_connection``
        with exact repository/permission restrictions and returned
        scope/expiry validation, then shaped through the shared bound-header
        wire (see :meth:`headers_from_bound_credential`). The read acts as the
        owner the work belongs to; a connection of another owner, or without
        ownership, fails closed. Suspension, key changes, and disablement
        surface through the acquirer's existing invalidation/revocation checks.
        ``revision_reader`` optionally supplies the service-backed
        ACTIVE-revision read so post-load connection changes still revoke.
        """

        from moonmind.auth.github_app_wiring import (
            acquire_bound_headers_for_connection,
        )
        from moonmind.workflows.executions.repository_contract import (
            connection_caller,
        )

        ownership = getattr(connection, "ownership", None)
        if ownership is None:
            raise ValueError(
                "GitHub App read requires a connection with recorded ownership"
            )
        owner_id = await current_owner_id()
        caller = connection_caller(
            principal_ref=owner_id,
            principal_scope=owner_scope(owner_id),
            ownership=ownership,
        )
        if caller is None:
            raise ValueError("GitHub App connection is not available to this work")
        principal_ref, principal_scope = caller
        headers, _redact = await acquire_bound_headers_for_connection(
            connection,
            operations=tuple(operations),
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            execution_owner=f"github-service:{'+'.join(operations)}:{repository}",
            repository_display=repository,
            repository=repository,
            revision_reader=revision_reader,
        )
        return headers

    async def get_authenticated_user(
        self,
        *,
        token: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Resolve the account behind *token* via ``GET /user``.

        Returns ``(identity, failure)`` where identity is ``{"id": int,
        "login": str}`` and failure is a structured diagnostic dict. The
        lookup uses the exact search credential; callers must not substitute
        another credential or cache across credentials. Only public identity
        fields are required. App/installation tokens that cannot identify a
        user return an ``unsupported_identity`` failure.
        """
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.get(
                    "https://api.github.com/user",
                    headers=self._github_headers(token),
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in {401, 403}:
                    return None, {
                        "reasonCode": "identity_auth_failure",
                        "httpStatus": status,
                        "summary": (
                            "MoonMind could not determine the GitHub account used "
                            'for this search. Use a user-associated GitHub credential, '
                            'or explicitly enable "Include issues created by other users".'
                        ),
                    }
                if status == 429:
                    return None, {
                        "reasonCode": "provider_rate_limited",
                        "httpStatus": status,
                        "summary": "GitHub rate limit reached while resolving the search account.",
                    }
                if status >= 500:
                    return None, {
                        "reasonCode": "provider_unavailable",
                        "httpStatus": status,
                        "summary": "GitHub is unavailable while resolving the search account.",
                    }
                return None, {
                    "reasonCode": "identity_unavailable",
                    "httpStatus": status,
                    "summary": (
                        "MoonMind could not determine the GitHub account used "
                        'for this search. Use a user-associated GitHub credential, '
                        'or explicitly enable "Include issues created by other users".'
                    ),
                }
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return None, {
                    "reasonCode": "provider_unavailable",
                    "summary": f"GitHub identity lookup failed: {exc.__class__.__name__}.",
                }
            except ValueError as exc:
                return None, {
                    "reasonCode": "identity_unavailable",
                    "summary": f"GitHub identity response was invalid: {exc.__class__.__name__}.",
                }
        if not isinstance(payload, Mapping):
            return None, {
                "reasonCode": "identity_unavailable",
                "summary": (
                    "MoonMind could not determine the GitHub account used "
                    'for this search. Use a user-associated GitHub credential, '
                    'or explicitly enable "Include issues created by other users".'
                ),
            }
        user_id = payload.get("id")
        login = payload.get("login")
        if (
            type(user_id) is not int
            or user_id <= 0
            or not isinstance(login, str)
            or not login.strip()
        ):
            return None, {
                "reasonCode": "identity_unavailable",
                "summary": (
                    "MoonMind could not determine the GitHub account used "
                    'for this search. Use a user-associated GitHub credential, '
                    'or explicitly enable "Include issues created by other users".'
                ),
            }
        # GitHub Apps / installations expose a slug login without a user id
        # usable for author comparison; do not infer a human author.
        account_type = str(payload.get("type") or "").strip().lower()
        if account_type and account_type not in {"user", "bot"}:
            return None, {
                "reasonCode": "unsupported_identity",
                "summary": (
                    "MoonMind could not determine the GitHub account used "
                    'for this search. Use a user-associated GitHub credential, '
                    'or explicitly enable "Include issues created by other users".'
                ),
            }
        return {"id": user_id, "login": login.strip()}, None

    @staticmethod
    def _github_rate_limit_event(response: httpx.Response) -> ProviderFailureEvent | None:
        """Decode GitHub's documented 403/429 limit contract at the adapter."""
        if response.status_code not in {403, 429}:
            return None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        structured_limit = (
            response.status_code == 429
            or response.headers.get("x-ratelimit-remaining") == "0"
            or bool(response.headers.get("retry-after"))
        )
        reset_at = None
        if response.headers.get("x-ratelimit-remaining") == "0":
            try:
                reset_at = datetime.fromtimestamp(
                    int(response.headers["x-ratelimit-reset"]), timezone.utc
                ).isoformat()
            except (KeyError, ValueError, OverflowError, OSError):
                pass
        event = build_provider_failure_event(
            provider_error_class=PROVIDER_ERROR_CLASS_RATE_LIMIT if structured_limit else None,
            reason=payload.get("message") if isinstance(payload, Mapping) else None,
            retry_after_seconds=response.headers.get("retry-after"),
            reset_at=reset_at,
        )
        return event if event and event.provider_error_class == PROVIDER_ERROR_CLASS_RATE_LIMIT else None

    def _issue_http_failure(
        self,
        response: httpx.Response,
        *,
        flag: str,
        operation: str,
        fallback: str,
        denied_statuses: frozenset[int],
        target: str = "",
    ) -> dict[str, Any]:
        """Map one rejected issue request; an exhausted limit is never a denial.

        Every issue read and write shares this mapping so renewal,
        reconciliation and finalization can wait for GitHub's reset instead
        of treating a throttled issue as forbidden.
        """
        status = response.status_code
        detail = self._github_permission_summary(response)
        rate_limit = self._github_rate_limit_event(response)
        if rate_limit is None:
            return {
                flag: False,
                "reasonCode": "denied" if status in denied_statuses else fallback,
                "httpStatus": status,
                "summary": f"{operation} failed with HTTP {status}{target}. {detail}".strip(),
            }
        retry_after = resolve_provider_cooldown_seconds(
            rate_limit, now=datetime.now(timezone.utc), default_seconds=60
        )
        return {
            flag: False,
            "reasonCode": "rate_limited",
            "httpStatus": status,
            "retryAfterSeconds": retry_after,
            **({"resetAt": rate_limit.reset_at} if rate_limit.reset_at else {}),
            "summary": (
                f"{operation} rate limited with HTTP {status}{target}; "
                f"retry after {retry_after} seconds. {detail}"
            ).strip(),
        }

    @staticmethod
    def _github_permission_summary(response: httpx.Response | None) -> str:
        if response is None:
            return ""
        from moonmind.utils.logging import redact_sensitive_text

        parts: list[str] = []
        try:
            body = response.json()
        except Exception:
            body = {}
        if isinstance(body, dict):
            message = redact_sensitive_text(str(body.get("message") or "")).strip()
            if message:
                parts.append(message)
            documentation_url = redact_sensitive_text(
                str(body.get("documentation_url") or "")
            ).strip()
            if documentation_url:
                parts.append(documentation_url)
        accepted = str(
            response.headers.get("X-Accepted-GitHub-Permissions")
            or response.headers.get("x-accepted-github-permissions")
            or ""
        ).strip()
        if accepted:
            parts.append(f"accepted permissions: {redact_sensitive_text(accepted)}")
        return "; ".join(parts)

    @staticmethod
    def _head_query_for_repo(*, repo: str, head: str) -> str:
        if ":" in head:
            return head
        owner = repo.split("/", 1)[0]
        return f"{owner}:{head}"

    @staticmethod
    def _pull_request_matches_head_base(
        pr_data: Mapping[str, Any],
        *,
        repo: str,
        head: str,
        base: str,
    ) -> bool:
        head_data = pr_data.get("head")
        base_data = pr_data.get("base")
        if not isinstance(head_data, Mapping) or not isinstance(base_data, Mapping):
            return False
        if str(base_data.get("ref") or "") != base:
            return False

        expected_head_ref = head.split(":", 1)[1] if ":" in head else head
        if str(head_data.get("ref") or "") != expected_head_ref:
            return False
        # GitHub owner/repository identities are case-insensitive.
        if ":" in head:
            expected_repo_owner = head.split(":", 1)[0]
            head_repo = head_data.get("repo")
            full_name = (
                str(head_repo.get("full_name") or "")
                if isinstance(head_repo, Mapping)
                else ""
            )
            return bool(full_name) and full_name.lower().startswith(
                f"{expected_repo_owner.lower()}/"
            )
        head_repo = head_data.get("repo")
        if isinstance(head_repo, Mapping):
            full_name = str(head_repo.get("full_name") or "")
            return full_name.lower() == repo.lower()
        return False

    async def _find_open_pull_request(
        self,
        client: httpx.AsyncClient,
        *,
        repo: str,
        head: str,
        base: str,
        headers: Mapping[str, str],
    ) -> Mapping[str, Any] | None:
        get = getattr(client, "get", None)
        if not callable(get):
            return None
        try:
            response = await get(
                f"https://api.github.com/repos/{repo}/pulls",
                headers=dict(headers),
                params={
                    "state": "open",
                    "head": self._head_query_for_repo(repo=repo, head=head),
                    "base": base,
                    "per_page": 10,
                },
            )
            if not isinstance(response, httpx.Response):
                return None
            response.raise_for_status()
        except (
            httpx.HTTPStatusError,
            httpx.TransportError,
            httpx.TimeoutException,
        ) as exc:
            logger.warning(
                "GitHub existing PR lookup failed for %s head=%s base=%s: %s",
                repo,
                head,
                base,
                exc.__class__.__name__,
            )
            # Unavailable readback is not evidence of absence. The create
            # caller classifies the failure; no POST may follow this read.
            raise
        data = response.json()
        if not isinstance(data, list):
            return None
        for item in data:
            if isinstance(item, Mapping) and self._pull_request_matches_head_base(
                item,
                repo=repo,
                head=head,
                base=base,
            ):
                return item
        return None

    @classmethod
    def _permission_blocker(
        cls,
        *,
        response: httpx.Response,
        evidence_source: str,
        missing_permission: str,
        summary: str,
    ) -> dict[str, Any]:
        detail = cls._github_permission_summary(response)
        return {
            "kind": "readiness_evidence_unavailable",
            "summary": f"{summary}" + (f" {detail}" if detail else ""),
            "retryable": False,
            "source": "github",
            "evidenceSource": evidence_source,
            "missingPermission": missing_permission,
        }

    @staticmethod
    def _profile_checklist(mode: str) -> list[dict[str, Any]]:
        profile = GitHubService.github_permission_profiles().get(
            mode,
            GitHubService.github_permission_profiles()["publish"],
        )
        items = [
            {
                "permission": permission,
                "level": level,
                "required": True,
                "status": "not_checked",
            }
            for permission, level in profile.required_permissions.items()
        ]
        items.extend(
            {
                "permission": permission,
                "level": level,
                "required": False,
                "status": "not_checked",
            }
            for permission, level in profile.optional_permissions.items()
        )
        return items

    @staticmethod
    def _mark_probe_permission(
        checklist: list[dict[str, Any]],
        *,
        permission: str,
        success: bool,
        verified_level: str = "read",
    ) -> None:
        for item in checklist:
            if item["permission"] != permission or not item["required"]:
                continue
            if not success:
                item["status"] = "failed"
            elif item["level"] == verified_level:
                item["status"] = "passed"
            else:
                item["status"] = f"verified_{verified_level}_access"

    @classmethod
    def _probe_checks_for_mode(
        cls,
        *,
        repo: str,
        mode: str,
    ) -> list[dict[str, str | None]]:
        """Return relative read paths; ``{ref}`` marks the selected branch."""

        profile = cls.github_permission_profiles().get(
            mode,
            cls.github_permission_profiles()["publish"],
        )
        required = profile.required_permissions
        ref = "{ref}"
        checks: list[dict[str, str | None]] = [
            {
                "field": "repositoryAccessible",
                "path": f"/repos/{repo}",
                "operation": "repository",
                "permission": None,
            }
        ]
        if "Contents" in required:
            checks.append(
                {
                    "field": "defaultBranchAccessible",
                    "path": f"/repos/{repo}/branches/{ref}",
                    "operation": "branch",
                    "permission": "Contents",
                }
            )
        if "Pull requests" in required:
            checks.append(
                {
                    "field": "pullRequestAccessible",
                    "path": f"/repos/{repo}/pulls?per_page=1",
                    "operation": "pulls",
                    "permission": "Pull requests",
                }
            )
        if "Commit statuses" in required:
            checks.append(
                {
                    "field": None,
                    "path": f"/repos/{repo}/commits/{ref}/status",
                    "operation": "commit_statuses",
                    "permission": "Commit statuses",
                }
            )
        if "Checks" in required:
            checks.append(
                {
                    "field": None,
                    "path": f"/repos/{repo}/commits/{ref}/check-runs",
                    "operation": "checks",
                    "permission": "Checks",
                }
            )
        if "Issues" in required:
            checks.append(
                {
                    "field": None,
                    "path": f"/repos/{repo}/issues?per_page=1",
                    "operation": "issues",
                    "permission": "Issues",
                }
            )
        return checks

    async def probe_token(
        self,
        *,
        repo: str,
        mode: str = "publish",
        base_branch: str | None = None,
        github_token: str | None = None,
        credential: Any | None = None,
        connection: Any | None = None,
        revision_reader: Any | None = None,
        admitted_repositories: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Observe read access with selected authority; never claim write access.

        A selected connection retains its trusted endpoint and typed acquisition
        path, including bound App installation tokens. Other selected
        credentials read a repository covered by the token's GitHub owner,
        its saved ``admitted_repositories``, or its own permitted repositories. A token
        usually sees more than its connection admits. ``credential`` remains
        available to historical callers with already-resolved credentials. Only
        callers without either selection use the legacy deployment resolver.
        """

        from moonmind.auth.bound_acquisition import (
            BOUND_ISSUER_FAILED,
            BOUND_UNAVAILABLE,
            BoundAccessError,
        )
        from moonmind.auth.github_app_wiring import (
            github_api_base_for,
            permitted_repositories_for,
        )
        from moonmind.auth.github_credentials import (
            resolve_connection_github_credential,
            resolve_github_credential,
        )

        checklist = self._profile_checklist(mode)
        result: dict[str, Any] = {
            "repo": repo,
            "mode": mode,
            "credentialSource": {
                "sourceKind": getattr(
                    getattr(connection, "credential", None), "source", "missing"
                ),
                "sourceName": getattr(connection, "id", None),
                "resolved": False,
            },
            "repositoryAccessible": None,
            "defaultBranchAccessible": None,
            "pullRequestAccessible": None,
            "remoteDefaultBranch": None,
            "testedBranch": None,
            "reportedPermissions": None,
            "retryAfterSeconds": None,
            "observations": {
                "read": "not_checked",
                "branch": "not_checked",
                "write": "untested",
            },
            "permissionChecklist": checklist,
            "diagnostics": [],
            "limitations": [
                (
                    "Fine-grained personal access tokens must target the repository "
                    "resource owner and include the selected repository."
                ),
                (
                    "Organization approval, outside-collaborator restrictions, "
                    "multi-organization automation, and SSH-only remotes may require "
                    "a classic PAT or GitHub App instead."
                ),
            ],
        }
        api_base = "https://api.github.com"
        app_read_scope = (
            connection is not None and connection.credential.source == "github_app"
        )
        if connection is not None and not app_read_scope:
            # Bound App issuance enforces its own repository restriction; a
            # PAT does not, so refuse before reading its secret or GitHub.
            admitted = {
                str(name).strip().casefold()
                for name in (
                    *admitted_repositories,
                    *permitted_repositories_for(connection),
                )
                if str(name).strip()
            }
            owner_grants_read = (
                "read" in connection.allowed_operations
                and connection.github_owner_matches(repo.strip())
            )
            if repo.strip().casefold() not in admitted and not owner_grants_read:
                result["diagnostics"].append(
                    {
                        "operation": "repository_assignment",
                        "message": (
                            f"{repo} is not assigned to this connection. Check its "
                            "repository or GitHub owner association before testing."
                        ),
                        "retryable": False,
                    }
                )
                return result
        try:
            if connection is not None:
                # Validate the deployment-controlled trust policy before reading
                # a PAT or signing an App JWT for this connection.
                api_base = github_api_base_for(connection.endpoint_ref)
            if app_read_scope:
                headers = await self.bound_app_headers_for_connection(
                    connection,
                    repository=repo,
                    operations=("read",),
                    revision_reader=revision_reader,
                )
                result["credentialSource"]["resolved"] = True
            else:
                if connection is not None:
                    resolved = await resolve_connection_github_credential(
                        connection, repo=repo
                    )
                elif credential is not None:
                    resolved = credential
                else:
                    resolved = await resolve_github_credential(github_token, repo=repo)
                result["credentialSource"] = resolved.safe_source_dict()
                if not resolved.token:
                    retryable = bool(getattr(resolved, "retryable", False))
                    if retryable:
                        result["observations"]["read"] = "unavailable"
                    result["diagnostics"].append(
                        {
                            "operation": "resolve_github_credential",
                            "message": resolved.safe_summary,
                            "retryable": retryable,
                        }
                    )
                    return result
                headers = self._github_headers(resolved.token)
        except BoundAccessError as exc:
            retryable = exc.code in {BOUND_UNAVAILABLE, BOUND_ISSUER_FAILED}
            if retryable:
                result["observations"]["read"] = "unavailable"
            result["diagnostics"].append(
                {
                    "operation": "resolve_github_credential",
                    "message": str(exc),
                    "retryable": retryable,
                }
            )
            return result

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            checks = self._probe_checks_for_mode(repo=repo, mode=mode)
            if app_read_scope:
                # This issuance carries contents/metadata only. A failure on
                # another endpoint would describe our narrowed token, not the
                # connection's capabilities, so leave those checks untested.
                checks = [
                    check
                    for check in checks
                    if check["operation"] in {"repository", "branch"}
                ]
                result["limitations"].append(
                    "GitHub App probes use a read-scoped installation token; "
                    "pull requests, commit statuses, checks, and issues are not tested."
                )
            ref = (base_branch or "").strip()
            for check in checks:
                field = check["field"]
                path = str(check["path"])
                operation = str(check["operation"])
                permission = check["permission"]
                if "{ref}" in path:
                    if not ref:
                        # No branch was observed; do not guess one.
                        continue
                    if ref in {".", ".."}:
                        # URL encoders preserve dots; HTTP clients normalize
                        # these invalid refs into a different API endpoint.
                        result["diagnostics"].append(
                            {
                                "operation": "branch",
                                "message": "A branch reference cannot be '.' or '..'.",
                                "retryable": False,
                            }
                        )
                        return result
                    path = path.replace("{ref}", quote(ref, safe=""))
                    if operation == "branch":
                        result["testedBranch"] = ref
                try:
                    # Only a relative API path contains request data. Attach it
                    # to the trusted deployment endpoint after substituting refs.
                    response = await client.get(
                        api_base.rstrip("/") + path, headers=headers
                    )
                    response.raise_for_status()
                    if field:
                        result[field] = True
                    if operation == "repository":
                        result["observations"]["read"] = "verified"
                        payload = self._probe_json_object(response)
                        default_branch = (
                            str(payload.get("default_branch") or "").strip() or None
                        )
                        result["remoteDefaultBranch"] = default_branch
                        result["reportedPermissions"] = self._probe_reported_permissions(
                            payload
                        )
                        ref = ref or default_branch or ""
                    elif operation == "branch":
                        result["observations"]["branch"] = "verified"
                    if permission:
                        self._mark_probe_permission(
                            result["permissionChecklist"],
                            permission=str(permission),
                            success=True,
                        )
                    continue
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    unavailable = self._record_probe_http_failure(
                        result, operation=operation, response=exc.response
                    )
                    if unavailable:
                        if operation == "repository":
                            result["observations"]["read"] = "unavailable"
                        elif operation == "branch":
                            result["observations"]["branch"] = "unavailable"
                    elif operation == "branch" and status_code in {404, 409}:
                        # A missing branch says nothing about Contents access.
                        result[str(field)] = False
                        branch_kind = (
                            "empty_repository"
                            if status_code == 409
                            else await self._probe_missing_branch_kind(
                                client,
                                api_base=api_base,
                                repo=repo,
                                headers=headers,
                                result=result,
                            )
                        )
                        result["observations"]["branch"] = branch_kind
                        ref = ""
                        if branch_kind != "unavailable":
                            if branch_kind == "denied" and permission:
                                self._mark_probe_permission(
                                    result["permissionChecklist"],
                                    permission=str(permission),
                                    success=False,
                                )
                            continue
                        # The listing read was throttled or failed: stop.
                        unavailable = True
                    else:
                        if field:
                            result[field] = False
                        if operation == "repository":
                            # GitHub hides unshared private repositories as 404.
                            result["observations"]["read"] = (
                                "not_found" if status_code == 404 else "denied"
                            )
                        elif operation == "branch":
                            result["observations"]["branch"] = "denied"
                        if permission:
                            self._mark_probe_permission(
                                result["permissionChecklist"],
                                permission=str(permission),
                                success=False,
                            )
                except (httpx.TransportError, httpx.TimeoutException) as exc:
                    # An outage is not denied access: leave the field unknown.
                    unavailable = True
                    if operation == "repository":
                        result["observations"]["read"] = "unavailable"
                    elif operation == "branch":
                        result["observations"]["branch"] = "unavailable"
                    result["diagnostics"].append(
                        {
                            "operation": operation,
                            "message": exc.__class__.__name__,
                            "retryable": True,
                        }
                    )
                if unavailable or operation == "repository":
                    # A throttle or outage ends the test rather than spending
                    # more requests, and nothing else is observable about an
                    # unreadable repository. Remaining checks stay unchecked.
                    break
        return result

    @staticmethod
    def _probe_json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _probe_reported_permissions(payload: Mapping[str, Any]) -> dict[str, bool] | None:
        """Permission metadata GitHub reports; it is not an observed write."""

        permissions = payload.get("permissions")
        if not isinstance(permissions, Mapping):
            return None
        reported = {
            str(name): value
            for name, value in permissions.items()
            if isinstance(value, bool)
        }
        return reported or None

    def _record_probe_http_failure(
        self,
        result: dict[str, Any],
        *,
        operation: str,
        response: httpx.Response,
    ) -> bool:
        """Record one failed probe read; report whether it was a throttle/outage."""

        rate_limit = self._github_rate_limit_event(response)
        unavailable = response.status_code >= 500 or rate_limit is not None
        diagnostic: dict[str, Any] = {
            "operation": operation,
            "httpStatus": response.status_code,
            "message": self._github_permission_summary(response),
            "retryable": unavailable,
        }
        if rate_limit is not None:
            retry_after = resolve_provider_cooldown_seconds(
                rate_limit,
                now=datetime.now(timezone.utc),
                default_seconds=60,
            )
            result["retryAfterSeconds"] = retry_after
            diagnostic["retryAfterSeconds"] = retry_after
        result["diagnostics"].append(diagnostic)
        return unavailable

    async def _probe_missing_branch_kind(
        self,
        client: httpx.AsyncClient,
        *,
        api_base: str,
        repo: str,
        headers: Mapping[str, str],
        result: dict[str, Any],
    ) -> str:
        """Tell an empty repository from a missing branch with one read.

        A throttle or outage on that read is ``unavailable``, not a missing
        branch; the caller then stops probing.
        """

        operation = "branch_listing"
        try:
            response = await client.get(
                f"{api_base}/repos/{repo}/branches?per_page=1", headers=headers
            )
            response.raise_for_status()
            branches = response.json()
        except httpx.HTTPStatusError as exc:
            if self._record_probe_http_failure(
                result, operation=operation, response=exc.response
            ):
                return "unavailable"
            return "denied" if exc.response.status_code in {401, 403} else "not_found"
        except httpx.HTTPError as exc:
            result["diagnostics"].append(
                {
                    "operation": operation,
                    "message": exc.__class__.__name__,
                    "retryable": True,
                }
            )
            return "unavailable"
        except ValueError:
            return "not_found"
        if isinstance(branches, list):
            return "missing" if branches else "empty_repository"
        return "not_found"

    # -- PR operations ----------------------------------------------------

    async def create_pull_request(
        self,
        *,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
        github_token: str | None = None,
    ) -> CreatePRResult:
        """Create a GitHub pull request via REST API."""

        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=("review_request",),
        )
        if not token:
            return CreatePRResult(
                created=False,
                summary=resolution_error or self._missing_auth_summary("create a PR"),
            )

        api_url = f"https://api.github.com/repos/{repo}/pulls"
        headers = self._github_headers(token)
        payload = {"title": title, "head": head, "base": base, "body": body}
        if draft:
            # Only applies to the create branch below; GitHub does not allow
            # flipping an existing PR to draft via the PATCH metadata update.
            payload["draft"] = True

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                existing_pr = await self._find_open_pull_request(
                    client,
                    repo=repo,
                    head=head,
                    base=base,
                    headers=headers,
                )
                if existing_pr is not None:
                    existing_url = str(existing_pr.get("html_url") or "")
                    if draft and not bool(existing_pr.get("draft")):
                        return CreatePRResult(
                            url=existing_url or None,
                            created=False,
                            adopted=False,
                            summary=(
                                "draft PR requested but an existing "
                                "non-draft pull request already exists for "
                                f"{head} -> {base}: "
                                f"{existing_url or 'unknown URL'}"
                            ),
                            head_sha=(existing_pr.get("head") or {}).get("sha"),
                        )
                    # Adoption is not a metadata update (#4018): a later
                    # actor's title/body edits survive. Consumers verify the
                    # returned head SHA before treating adoption as success.
                    return CreatePRResult(
                        url=existing_url or None,
                        created=False,
                        adopted=bool(existing_url),
                        summary=(
                            "adopted existing PR without metadata update: "
                            f"{existing_url or 'unknown URL'}"
                        ),
                        head_sha=(existing_pr.get("head") or {}).get("sha"),
                    )
                response = await client.post(
                    api_url, headers=headers, json=payload
                )
                response.raise_for_status()
                data = response.json()
                return CreatePRResult(
                    url=data.get("html_url"),
                    created=True,
                    adopted=False,
                    summary=f"PR created successfully: {data.get('html_url')}",
                    head_sha=(data.get("head") or {}).get("sha"),
                )
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                resp_body = (
                    exc.response.text[:500] if exc.response else "(no body)"
                )
                logger.error(
                    "GitHub create PR API returned HTTP %s for %s: %s",
                    status_code,
                    repo,
                    resp_body,
                )
                rate_limit = self._github_rate_limit_event(exc.response)
                return CreatePRResult(
                    created=False,
                    retryable=status_code >= 500 or rate_limit is not None,
                    retry_after_seconds=(
                        resolve_provider_cooldown_seconds(
                            rate_limit, now=datetime.now(timezone.utc), default_seconds=60
                        ) + 1
                        if rate_limit is not None else None
                    ),
                    summary=(
                        f"GitHub create PR failed with HTTP {status_code}"
                        f" for {repo}."
                        + (
                            f" {self._github_permission_summary(exc.response)}"
                            if self._github_permission_summary(exc.response)
                            else ""
                        )
                    ),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                logger.error(
                    "GitHub create PR request failed for %s: %s",
                    repo,
                    exc.__class__.__name__,
                )
                return CreatePRResult(
                    created=False,
                    retryable=True,
                    summary=(
                        f"GitHub create PR request failed:"
                        f" {exc.__class__.__name__}"
                    ),
                )

    async def sync_pull_request_unverified_criteria(
        self, *, repo: str, pr_url: str, section: str,
        expected_head_sha: str | None = None,
        admitted_workflow_id: str | None = None,
    ) -> bool:
        """Append a revision-labelled disclosure without editing shared PR prose.

        GitHub does not provide compare-and-swap for a PR body. An immutable
        comment keeps concurrent human edits safe; exact content identifies a
        confirmed or lost-acknowledgment attempt on retry. Concurrent publishers
        can duplicate a comment, but cannot overwrite another actor's work.
        """
        from moonmind.auth.github_app_wiring import github_api_base_for

        # Omitted heads are retained-history compatibility. New workflows bind
        # disclosure to the candidate whose acceptance evidence they consumed.
        if expected_head_sha is not None and not expected_head_sha.strip():
            raise ValueError("Expected PR head must not be blank")
        parsed = re.fullmatch(
            r"https://([^/@\s]+)/([^/]+)/([^/]+)/pull/([1-9][0-9]*)/?", pr_url
        )
        if not parsed or f"{parsed[2]}/{parsed[3]}".lower() != repo.lower():
            raise ValueError(
                "Unverified criteria PR must belong to the workflow repository"
            )
        api_base = github_api_base_for(f"https://{parsed[1]}")
        # Direct public-GitHub calls retain their existing default resolution;
        # enterprise destinations must bind even a default connection to its host.
        if admitted_workflow_id is None and api_base != "https://api.github.com":
            admitted_workflow_id = ""
        headers, error = await self._operation_headers(
            None, repo=repo, admitted_workflow_id=admitted_workflow_id,
            operation="review_request", action="update PR verification disclosure",
            api_base=api_base,
        )
        if headers is None:
            raise ValueError(error or "Repository authority cannot update PR disclosure")
        api_url = f"{api_base}/repos/{repo}/pulls/{parsed[4]}"
        comments_url = f"{api_base}/repos/{repo}/issues/{parsed[4]}/comments"
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
            async def read_head() -> str:
                response = await client.get(api_url, headers=headers)
                response.raise_for_status()
                document = response.json()
                if not isinstance(document, Mapping) or document.get("state") != "open":
                    raise ValueError(
                        "Unverified criteria can only be synchronized on an open PR"
                    )
                head = document.get("head")
                revision = head.get("sha") if isinstance(head, Mapping) else None
                if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
                    raise ValueError("PR head is unavailable for verification disclosure")
                if expected_head_sha is not None and revision != expected_head_sha:
                    raise ValueError(
                        "PR head no longer matches the accepted verification candidate"
                    )
                return revision

            revision = await read_head()
            section = section.strip().replace("<!--", "&lt;!--")
            digest = hashlib.sha256(section.encode("utf-8")).hexdigest()
            prefix = f"<!-- moonmind:unverified:head={revision}:sha256="
            disclosure = (
                f"{prefix}{digest} -->\n"
                f"## MoonMind verification disclosure for commit `{revision}`\n\n"
                "The latest MoonMind disclosure for this commit supersedes earlier "
                "disclosures for the same commit; earlier comments and the initial "
                "PR description remain historical.\n\n"
                + (section or "This verification report records no Unverified criteria.")
            )
            async def read_comments(page: int) -> tuple[list[dict], httpx.Response]:
                response = await client.get(
                    comments_url, headers=headers, params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                comments = response.json()
                if (not isinstance(comments, list) or len(comments) > 100
                    or any(not isinstance(comment, Mapping) or not isinstance(comment.get("body"), str)
                        for comment in comments)):
                    raise ValueError("GitHub PR comment history is malformed")
                return comments, response

            first, response = await read_comments(1)
            last_url = response.links.get("last", {}).get("url")
            page = 1
            if last_url:
                try:
                    hints = httpx.URL(last_url).params.get_list("page")
                except httpx.InvalidURL as exc:
                    raise ValueError("GitHub PR comment pagination is malformed") from exc
                if len(hints) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", hints[0]):
                    raise ValueError("GitHub PR comment pagination is malformed")
                page = int(hints[0])
            if response.links.get("next") and page == 1:
                raise ValueError("GitHub PR comment pagination is missing its last page")
            latest = None
            # Only the numeric hint is used; credentials never follow Link URLs.
            # Old disclosures outside the recent window may safely be reasserted.
            for _ in range(5):
                comments = first if page == 1 else (await read_comments(page))[0]
                latest = next((comment["body"] for comment in reversed(comments)
                    if comment["body"].startswith(prefix)), None)
                if latest is not None or page == 1:
                    break
                page -= 1
            # Pagination may take long enough for the accepted candidate to move.
            if await read_head() != revision:
                raise ValueError("PR head changed while reading verification disclosure")
            if latest == disclosure:
                return False
            response = await client.post(
                comments_url, headers=headers, json={"body": disclosure},
            )
            response.raise_for_status()
            comment = response.json()
            if not isinstance(comment, Mapping) or comment.get("body") != disclosure:
                raise ValueError("GitHub did not confirm the verification disclosure comment")
            return True

    async def reconcile_pull_request(
        self,
        *,
        repo: str,
        head: str,
        base: str,
        expected_head_sha: str,
        draft: bool,
        github_token: str,
    ) -> PullRequestReconciliation:
        """Observe an operation's PR outcome, including closed/merged, without writes.

        Only the admitted token is used; a missing one is unavailable rather
        than a reason to resolve ambient credentials. A failed or malformed
        lookup is never reported as confirmed absence. ``absent`` authorizes
        a create, so it also requires the head branch to hold
        ``expected_head_sha``: another actor's commit is never opened as
        this operation's pull request.
        """

        token = str(github_token or "").strip()
        if not token:
            return PullRequestReconciliation(
                state="unavailable",
                summary="admitted GitHub authority is required to reconcile a PR",
            )
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls",
                    headers=self._github_headers(token),
                    params={
                        "state": "all",
                        "head": self._head_query_for_repo(repo=repo, head=head),
                        "base": base,
                        "per_page": 30,
                    },
                )
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return PullRequestReconciliation(
                state="unavailable",
                retryable=True,
                summary=f"GitHub PR reconciliation failed: {exc.__class__.__name__}",
            )
        if not isinstance(data, list):
            return PullRequestReconciliation(
                state="unavailable",
                retryable=True,
                summary="GitHub PR reconciliation returned an unexpected payload",
            )
        matching = [
            item
            for item in data
            if isinstance(item, Mapping)
            and self._pull_request_matches_head_base(
                item, repo=repo, head=head, base=base
            )
        ]

        def observed(item: Mapping[str, Any], state: str) -> PullRequestReconciliation:
            number = item.get("number")
            return PullRequestReconciliation(
                state=state,
                url=str(item.get("html_url") or "") or None,
                number=number if isinstance(number, int) else None,
                headSha=str((item.get("head") or {}).get("sha") or "") or None,
                summary=f"{state} pull request {item.get('html_url') or ''}".strip(),
            )

        open_items = [item for item in matching if item.get("state") == "open"]
        if open_items:
            item = open_items[0]
            head_sha = str((item.get("head") or {}).get("sha") or "")
            if (
                len(open_items) == 1
                and head_sha == expected_head_sha
                and bool(item.get("draft")) == bool(draft)
                and item.get("html_url")
            ):
                return observed(item, "matched")
            return observed(item, "mismatched")
        merged = [item for item in matching if item.get("merged_at")]
        if merged:
            return observed(merged[0], "merged")
        if matching:
            return observed(matching[0], "closed")
        return await self._reconcile_absent_head(
            repo=repo, head=head, expected_head_sha=expected_head_sha, token=token
        )

    async def _reconcile_absent_head(
        self, *, repo: str, head: str, expected_head_sha: str, token: str
    ) -> PullRequestReconciliation:
        from urllib.parse import quote

        owner, separator, branch = head.partition(":")
        if not separator:
            owner, branch = repo.partition("/")[0], head
        branch_repo = f"{owner}/{repo.partition('/')[2]}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(
                    f"https://api.github.com/repos/{branch_repo}/git/ref/heads/"
                    f"{quote(branch, safe='/')}",
                    headers=self._github_headers(token),
                )
                if response.status_code == 404:
                    # A just-pushed head may not be visible yet; never create
                    # without it, and let a bounded retry reconcile again.
                    return PullRequestReconciliation(
                        state="unavailable",
                        retryable=True,
                        summary="the head branch is not visible on GitHub",
                    )
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return PullRequestReconciliation(
                state="unavailable",
                retryable=True,
                summary=f"GitHub head branch lookup failed: {exc.__class__.__name__}",
            )
        target = data.get("object") if isinstance(data, Mapping) else None
        tip = str((target if isinstance(target, Mapping) else {}).get("sha") or "")
        if tip != expected_head_sha:
            return PullRequestReconciliation(
                state="mismatched",
                headSha=tip or None,
                summary="the head branch no longer holds the expected commit",
            )
        return PullRequestReconciliation(
            state="absent", summary="no pull request exists for this head and base"
        )

    async def open_pull_request_heads(
        self,
        *,
        repo: str,
        github_token: str,
        endpoint: str = "https://github.com",
    ) -> dict[str, str]:
        """Read a complete inventory of same-repository open PR branch tips.

        Absence can authorize new publication, so malformed or incomplete reads
        raise instead of returning an empty inventory. The caller revalidates
        each associated branch against its exact publication policy.
        """
        from moonmind.auth.github_app_wiring import github_api_base_for

        api_base = github_api_base_for(endpoint)
        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=repo,
            operation="read",
            admitted_workflow_id=None,
            action="reconcile a candidate's existing PR",
            api_base=api_base,
        )
        if headers is None:
            raise ValueError(resolution_error)
        root = f"{api_base}/repos/{repo}/pulls"
        origin = urlsplit(root)
        url = root + "?state=open&per_page=100"
        seen, heads = set(), {}
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            while url:
                target = urlsplit(url)
                query = httpx.QueryParams(target.query)
                if (
                    (target.scheme, target.netloc, target.path)
                    != (origin.scheme, origin.netloc, origin.path)
                    or target.fragment
                    or url in seen
                    or query.get("state") != "open"
                    or query.get("per_page") != "100"
                    or any(key not in {"state", "per_page", "page"} for key in query)
                ):
                    raise ValueError("Invalid PR inventory pagination")
                seen.add(url)
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    raise ValueError("Invalid PR inventory")
                for item in data:
                    if not isinstance(item, Mapping):
                        raise ValueError("Invalid PR inventory record")
                    if item.get("state") == "closed":
                        continue
                    head = item.get("head")
                    if item.get("state") != "open" or not isinstance(head, Mapping):
                        raise ValueError("Invalid PR inventory identity")
                    head_repo = head.get("repo")
                    if not isinstance(head_repo, Mapping) or not isinstance(
                        head_repo.get("full_name"), str
                    ):
                        raise ValueError("Invalid PR inventory repository")
                    if head_repo["full_name"].lower() != repo.lower():
                        continue
                    branch = head.get("ref")
                    sha = head.get("sha")
                    if (
                        not isinstance(branch, str)
                        or not branch.strip()
                        or not isinstance(sha, str)
                        or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) is None
                        or branch in heads
                        and heads[branch] != sha
                    ):
                        raise ValueError("Invalid PR inventory branch head")
                    heads[branch] = sha
                url = response.links.get("next", {}).get("url")
        return heads

    async def resolve_pull_request_selector(
        self,
        *,
        repo: str,
        selector: str,
        github_token: str | None = None,
        expected_head_sha: str | None = None,
        expected_base_branch: str | None = None,
        expected_draft: bool | None = None,
        endpoint: str = "https://github.com",
        admitted_workflow_id: str | None = None,
    ) -> PullRequestSelectorResult:
        """Resolve a selector, validating publication expectations when supplied."""

        repository = str(repo or "").strip()
        candidate = str(selector or "").strip()
        from moonmind.auth.github_app_wiring import github_api_base_for

        api_base = github_api_base_for(endpoint)
        if not repository or not candidate:
            return PullRequestSelectorResult(
                selectorType="invalid",
                reasonCode="selector_invalid",
                summary="PR resolution requires a repository and selector.",
            )

        try:
            pr_number = int(candidate)
        except ValueError:
            pr_number = 0
        publication_expected = any(
            value is not None
            for value in (expected_head_sha, expected_base_branch, expected_draft)
        )
        if pr_number > 0 and not publication_expected:
            return PullRequestSelectorResult(
                resolved=True,
                prNumber=pr_number,
                prUrl=f"https://github.com/{repository}/pull/{pr_number}",
                selectorType="number",
                reasonCode="resolved",
                summary=f"Resolved PR #{pr_number} from its numeric selector.",
            )

        parsed_url = self.parse_github_pr_url(candidate.rstrip("/"))
        if parsed_url is not None and not publication_expected:
            owner, repo_name, number_text = parsed_url
            url_repository = f"{owner}/{repo_name}"
            if url_repository.lower() != repository.lower():
                return PullRequestSelectorResult(
                    selectorType="url",
                    reasonCode="repository_mismatch",
                    summary=(
                        f"PR URL repository {url_repository} does not match "
                        f"requested repository {repository}."
                    ),
                )
            pr_number = int(number_text)
            return PullRequestSelectorResult(
                resolved=True,
                prNumber=pr_number,
                prUrl=f"https://github.com/{repository}/pull/{pr_number}",
                selectorType="url",
                reasonCode="resolved",
                summary=f"Resolved PR #{pr_number} from its GitHub URL.",
            )

        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=repository,
            admitted_workflow_id=admitted_workflow_id,
            operation="read",
            action="resolve a PR branch",
            api_base=api_base,
        )
        if headers is None:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="auth_unavailable",
                summary=resolution_error,
            )

        owner = repository.split("/", 1)[0]
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.get(
                    f"{api_base}/repos/{repository}/pulls",
                    headers=headers,
                    params={
                        "state": "open",
                        "head": f"{owner}:{candidate}",
                        "per_page": 20,
                    },
                )
                response.raise_for_status()
            except (httpx.HTTPStatusError, httpx.TransportError, httpx.TimeoutException) as exc:
                return PullRequestSelectorResult(
                    selectorType="branch",
                    reasonCode="github_lookup_failed",
                    summary=(
                        f"GitHub PR lookup failed for branch {candidate}: "
                        f"{exc.__class__.__name__}."
                    ),
                )

        data = response.json()
        if not isinstance(data, list):
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="github_response_invalid",
                summary="GitHub PR lookup returned an invalid pull-request inventory.",
            )
        matches = []
        for item in data:
            if not isinstance(item, Mapping):
                continue
            head = item.get("head")
            head = head if isinstance(head, Mapping) else {}
            head_repo = head.get("repo")
            head_repo = head_repo if isinstance(head_repo, Mapping) else {}
            if (
                str(head.get("ref") or "") == candidate
                and str(head_repo.get("full_name") or "").lower() == repository.lower()
            ):
                matches.append(item)

        if not matches:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="pull_request_not_found",
                summary=f"No open pull request found for branch {candidate} in {repository}.",
            )
        if len(matches) > 1:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="pull_request_ambiguous",
                summary=(
                    f"Multiple open pull requests found for branch {candidate} in "
                    f"{repository}; submit a PR number or URL."
                ),
            )

        match = matches[0]
        if expected_head_sha is not None and (
            str((match.get("head") or {}).get("sha") or "").lower()
            != expected_head_sha.lower()
        ):
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="head_sha_mismatch",
                summary="The pull-request head does not match the verified publication.",
            )
        base = match.get("base")
        base = base if isinstance(base, Mapping) else {}
        if expected_base_branch is not None and base.get("ref") != expected_base_branch:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="base_branch_mismatch",
                summary="The pull-request base does not match the publication target.",
            )
        if expected_draft is not None and match.get("draft") is not expected_draft:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="draft_state_mismatch",
                summary="The pull-request draft state does not match publication policy.",
            )
        pr_number = int(match.get("number") or 0)
        pr_url = str(match.get("html_url") or "").strip()
        if pr_number <= 0 or not pr_url:
            return PullRequestSelectorResult(
                selectorType="branch",
                reasonCode="github_response_invalid",
                summary="GitHub returned incomplete pull-request identity metadata.",
            )
        return PullRequestSelectorResult(
            resolved=True,
            prNumber=pr_number,
            prUrl=pr_url,
            selectorType="branch",
            reasonCode="resolved",
            summary=f"Resolved branch {candidate} to PR #{pr_number}.",
        )

    async def merge_pull_request(
        self,
        *,
        pr_url: str,
        merge_method: str = "merge",
        expected_head_sha: str | None = None,
        github_token: str | None = None,
        admitted_workflow_id: str | None = None,
    ) -> MergePRResult:
        """Merge a GitHub pull request by URL."""

        parsed = self.parse_github_pr_url(pr_url)
        if not parsed:
            return MergePRResult(
                pr_url=pr_url,
                merged=False,
                summary=f"Could not parse PR URL: {pr_url}",
            )

        owner, repo, pr_number = parsed
        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=f"{owner}/{repo}",
            admitted_workflow_id=admitted_workflow_id,
            operation="merge_request",
            action="merge a PR",
        )
        if headers is None:
            return MergePRResult(
                pr_url=pr_url,
                merged=False,
                summary=resolution_error,
            )

        api_url = (
            f"https://api.github.com/repos/{owner}/{repo}"
            f"/pulls/{pr_number}/merge"
        )
        payload = {"merge_method": merge_method}
        if expected_head_sha:
            payload["sha"] = expected_head_sha

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.put(
                    api_url, headers=headers, json=payload
                )
                response.raise_for_status()
                data = response.json()
                return MergePRResult(
                    pr_url=pr_url,
                    merged=data.get("merged", True),
                    merge_sha=data.get("sha"),
                    summary=(
                        f"PR {owner}/{repo}#{pr_number} merged successfully."
                    ),
                )
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                resp_body = (
                    exc.response.text[:500] if exc.response else "(no body)"
                )
                logger.error(
                    "GitHub merge API returned HTTP %s for %s: %s",
                    status_code,
                    pr_url,
                    resp_body,
                )
                return MergePRResult(
                    pr_url=pr_url,
                    merged=False,
                    summary=(
                        f"GitHub merge failed with HTTP {status_code}"
                        f" for PR {owner}/{repo}#{pr_number}."
                    ),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                logger.error(
                    "GitHub merge request failed for %s: %s",
                    pr_url,
                    exc.__class__.__name__,
                )
                return MergePRResult(
                    pr_url=pr_url,
                    merged=False,
                    summary=(
                        f"GitHub merge request failed:"
                        f" {exc.__class__.__name__}"
                    ),
                )

    async def update_pull_request_base(
        self,
        *,
        pr_url: str,
        new_base: str,
        github_token: str | None = None,
        admitted_workflow_id: str | None = None,
    ) -> tuple[bool, str]:
        """Update a GitHub PR's base (target) branch.

        Returns ``(success, summary)``.
        """

        parsed = self.parse_github_pr_url(pr_url)
        if not parsed:
            return False, f"Could not parse PR URL: {pr_url}"

        owner, repo, pr_number = parsed
        # Retargeting the base prepares the merge, under the same operation.
        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=f"{owner}/{repo}",
            admitted_workflow_id=admitted_workflow_id,
            operation="merge_request",
            action="update a PR base branch",
        )
        if headers is None:
            return False, str(resolution_error)

        api_url = (
            f"https://api.github.com/repos/{owner}/{repo}"
            f"/pulls/{pr_number}"
        )
        payload: dict[str, Any] = {"base": new_base}

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.patch(
                    api_url, headers=headers, json=payload
                )
                response.raise_for_status()
                return True, (
                    f"PR {owner}/{repo}#{pr_number} base updated"
                    f" to '{new_base}'."
                )
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                resp_body = (
                    exc.response.text[:500] if exc.response else "(no body)"
                )
                logger.error(
                    "GitHub update-base API returned HTTP %s for %s: %s",
                    status_code,
                    pr_url,
                    resp_body,
                )
                return False, (
                    f"Failed to update PR base to '{new_base}'"
                    f" (HTTP {status_code})."
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                logger.error(
                    "GitHub update-base request failed for %s: %s",
                    pr_url,
                    exc.__class__.__name__,
                )
                return False, (
                    f"GitHub update-base request failed:"
                    f" {exc.__class__.__name__}"
                )

    async def request_automated_review(
        self,
        *,
        repo: str,
        pr_number: int,
        expected_head_sha: str,
        provider: str,
        attempt_started_at: str,
        recorded_comment_id: int | None = None,
        github_token: str | None = None,
        expires_at: str | None = None,
        admitted_workflow_id: str | None = None,
    ) -> AutomatedReviewRequestResult:
        """Post exactly one automated review request for one exact head SHA.

        The request text is never supplied by a caller: it is the trusted
        command registered for *provider*.  When a previous attempt may have
        posted the comment without returning a response, the already recorded
        comment (or a comment created by this identity after
        ``attempt_started_at``) is adopted instead of posting again.
        """

        record = automated_review_provider_or_raise(provider)
        command = record.command
        expected_head_sha = str(expected_head_sha or "").strip()
        deadline = _parse_github_timestamp(expires_at)
        if expires_at is not None and deadline is None:
            raise ValueError("review request expires_at must be an ISO timestamp")

        def _result(**kwargs: Any) -> AutomatedReviewRequestResult:
            payload: dict[str, Any] = {
                "provider": record.provider,
                "command": command,
                "headSha": expected_head_sha,
            }
            payload.update(kwargs)
            return AutomatedReviewRequestResult.model_validate(payload)

        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=repo,
            admitted_workflow_id=admitted_workflow_id,
            operation="review_request",
            action="request an automated review",
        )
        if headers is None:
            return _result(
                status="unavailable",
                retryable=True,
                summary=resolution_error,
            )
        started_at = _parse_github_timestamp(attempt_started_at)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                pr_response = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                    headers=headers,
                )
                pr_response.raise_for_status()
                pr_data = pr_response.json()
            except httpx.HTTPStatusError as exc:
                return _result(
                    status="unavailable",
                    retryable=exc.response.status_code >= 500,
                    summary=(
                        "GitHub pull request state could not be fetched "
                        f"(HTTP {exc.response.status_code})."
                    ),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return _result(
                    status="unavailable",
                    retryable=True,
                    summary=(
                        "GitHub pull request state request failed: "
                        f"{exc.__class__.__name__}."
                    ),
                )

            head = pr_data.get("head") if isinstance(pr_data, dict) else {}
            observed_head_sha = (
                str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
            )
            if pr_data.get("merged") is True or pr_data.get("state") != "open":
                return _result(
                    status="pull_request_closed",
                    observedHeadSha=observed_head_sha or None,
                    summary="Pull request is not open; no review was requested.",
                )
            if expected_head_sha and observed_head_sha != expected_head_sha:
                return _result(
                    status="stale_head",
                    observedHeadSha=observed_head_sha or None,
                    summary=(
                        "Pull request head advanced before the review request "
                        "was posted."
                    ),
                )

            if recorded_comment_id:
                adopted = await self._read_issue_comment(
                    client=client,
                    repo=repo,
                    comment_id=recorded_comment_id,
                    headers=headers,
                )
                if adopted is not None:
                    return _result(
                        status="recorded",
                        observedHeadSha=observed_head_sha or None,
                        requestCommentId=adopted.get("id"),
                        requestCommentUrl=adopted.get("html_url"),
                        requestedAt=str(adopted.get("created_at") or "") or None,
                        actor=str(
                            (adopted.get("user") or {}).get("login") or ""
                        )
                        or None,
                        reconciled=True,
                        summary="Automated review request already recorded.",
                    )

            reconciled = await self._find_recent_request_comment(
                client=client,
                repo=repo,
                pr_number=pr_number,
                headers=headers,
                command=command,
                not_before=started_at,
            )
            if reconciled is not None:
                return _result(
                    status="reconciled",
                    observedHeadSha=observed_head_sha or None,
                    requestCommentId=reconciled.get("id"),
                    requestCommentUrl=reconciled.get("html_url"),
                    requestedAt=str(reconciled.get("created_at") or "") or None,
                    actor=str((reconciled.get("user") or {}).get("login") or "")
                    or None,
                    reconciled=True,
                    summary=(
                        "Adopted an automated review request created by this "
                        "identity after the attempt started."
                    ),
                )

            # A late acknowledgement must preserve a reconciled effect above.
            # Only a new POST is forbidden once the original gate expires,
            # including when reads or an Activity retry crossed the deadline.
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                return _result(
                    status="expired",
                    observedHeadSha=observed_head_sha or None,
                    retryable=False,
                    summary="Review deadline expired before a new request was posted.",
                )

            try:
                response = await client.post(
                    f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments",
                    headers=headers,
                    json={"body": command},
                )
                response.raise_for_status()
                created = response.json()
            except httpx.HTTPStatusError as exc:
                return _result(
                    status="failed",
                    observedHeadSha=observed_head_sha or None,
                    retryable=exc.response.status_code >= 500,
                    summary=(
                        "Automated review request comment failed with HTTP "
                        f"{exc.response.status_code}."
                    ),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                # Delivery is ambiguous: the next attempt reconciles against
                # comments created after ``attempt_started_at`` rather than
                # posting a second request.
                return _result(
                    status="unavailable",
                    observedHeadSha=observed_head_sha or None,
                    retryable=True,
                    summary=(
                        "Automated review request delivery was ambiguous: "
                        f"{exc.__class__.__name__}."
                    ),
                )

        return _result(
            status="requested",
            observedHeadSha=observed_head_sha or None,
            requestCommentId=created.get("id") if isinstance(created, dict) else None,
            requestCommentUrl=(
                created.get("html_url") if isinstance(created, dict) else None
            ),
            requestedAt=(
                str(created.get("created_at") or "") or None
                if isinstance(created, dict)
                else None
            ),
            actor=(
                str((created.get("user") or {}).get("login") or "") or None
                if isinstance(created, dict)
                else None
            ),
            summary=f"Requested an automated {record.provider} review.",
        )

    async def _read_issue_comment(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        comment_id: int,
        headers: dict[str, str],
    ) -> dict[str, Any] | None:
        try:
            response = await client.get(
                f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}",
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
        except (
            httpx.HTTPStatusError,
            httpx.TransportError,
            httpx.TimeoutException,
        ):
            return None
        return payload if isinstance(payload, dict) else None

    async def _find_recent_request_comment(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
        command: str,
        not_before: datetime | None,
    ) -> dict[str, Any] | None:
        url = (
            f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
            "?per_page=100&sort=created&direction=desc"
        )
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            comments = response.json()
        except (
            httpx.HTTPStatusError,
            httpx.TransportError,
            httpx.TimeoutException,
        ):
            return None
        if not isinstance(comments, list):
            return None
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            if _normalized_comment_body(comment.get("body")) != command.strip().lower():
                continue
            created_at = _parse_github_timestamp(comment.get("created_at"))
            if not_before is not None and (
                created_at is None or created_at < not_before
            ):
                continue
            return comment
        return None

    async def evaluate_pull_request_readiness(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        policy: dict[str, Any] | None = None,
        github_token: str | None = None,
        review_loop_enabled: bool = False,
        review_request: Mapping[str, Any] | None = None,
        admitted_workflow_id: str | None = None,
        required_check_policy: Mapping[str, Any] | None = None,
    ) -> PullRequestReadinessResult:
        """Evaluate GitHub readiness for a tracked pull request revision.

        ``required_check_policy`` is the ``requiredCheckPolicy`` an earlier
        evaluation returned; it replaces the branch protection reads while the
        observed head and base branch still match it.
        """

        headers, resolution_error = await self._operation_headers(
            github_token,
            repo=repo,
            admitted_workflow_id=admitted_workflow_id,
            operation="read",
            action="evaluate PR readiness",
        )
        if headers is None:
            return PullRequestReadinessResult(
                headSha=head_sha,
                ready=False,
                pullRequestOpen=None,
                checksComplete=None,
                checksPassing=None,
                automatedReviewComplete=None,
                policyAllowed=True,
                blockers=[
                    {
                        "kind": "external_state_unavailable",
                        "summary": resolution_error,
                        "retryable": True,
                        "source": "github",
                    }
                ],
            )

        policy = dict(policy or {})
        checks_required = policy.get("checks", "required") == "required"
        review_required = policy.get("automatedReview", "required") == "required"
        blockers: list[dict[str, Any]] = []
        observed_head_sha = head_sha
        observed_base_sha: str | None = None
        pr_open: bool | None = None
        pr_merged: bool | None = None
        checks_reported: bool | None = None
        checks_active_for_review = False
        checks_complete: bool | None = None
        checks_passing: bool | None = None
        automated_review_complete: bool | None = None
        automated_review_request_comment_id: int | None = None
        automated_review_requested_at: str | None = None
        automated_review_requests: list[dict[str, Any]] | None = None
        automated_review_completion_kind: str | None = None
        automated_review_completion_id: int | None = None
        automated_review_completed_at: str | None = None
        automated_review_request_failure: dict[str, Any] | None = None
        automated_review_request_stale: bool | None = None
        settled_check_policy: dict[str, Any] | None = None
        merge_conflicted = False

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                pr_response = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                    headers=headers,
                )
                pr_response.raise_for_status()
                pr_data = pr_response.json()
                if not isinstance(pr_data, dict):
                    raise TypeError("GitHub pull request body is malformed")
                pr_open = pr_data.get("state") == "open"
                pr_merged = bool(pr_data.get("merged"))
                head = pr_data.get("head") if isinstance(pr_data, dict) else {}
                if isinstance(head, dict):
                    observed_head_sha = str(
                        head.get("sha")
                        or ("" if review_loop_enabled and review_request else head_sha)
                    ).strip()
                elif review_loop_enabled and review_request:
                    observed_head_sha = ""
                base = pr_data.get("base") if isinstance(pr_data, dict) else {}
                if isinstance(base, dict):
                    observed_base_sha = str(base.get("sha") or "").strip() or None
                merge_conflicted = _pull_request_has_merge_conflicts(pr_data)
            except httpx.HTTPStatusError as exc:
                blockers.append(
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub pull request state could not be fetched "
                            f"(HTTP {exc.response.status_code})."
                        ),
                        "retryable": exc.response.status_code >= 500,
                        "source": "github",
                    }
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                blockers.append(
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub pull request state request failed: "
                            f"{exc.__class__.__name__}."
                        ),
                        "retryable": True,
                        "source": "github",
                    }
                )

            except (TypeError, ValueError) as exc:
                blockers.append(
                    self._review_evidence_read_failure(exc, source="pull_request")
                )

            if pr_open is False and pr_merged is not True:
                blockers.append(
                    {
                        "kind": "pull_request_closed",
                        "summary": "Pull request is closed.",
                        "retryable": False,
                        "source": "github",
                    }
                )

            active_review = bool(review_loop_enabled and review_request)
            if pr_open is True and pr_merged is not True and merge_conflicted:
                blockers.append(
                    {
                        "kind": "merge_conflict",
                        "summary": "Pull request has merge conflicts.",
                        "retryable": False,
                        "source": "github",
                    }
                )

            if (
                checks_required
                and bool(observed_head_sha)
                and pr_merged is not True
                and not any(
                    blocker.get("kind") != "merge_conflict" for blocker in blockers
                )
            ):
                check_evidence = await self._evaluate_github_checks(
                    client=client,
                    repo=repo,
                    head_sha=observed_head_sha,
                    headers=headers,
                    observe_active_ci=(
                        review_loop_enabled
                        and not review_request
                        and isinstance(head, dict)
                        and bool(observed_head_sha)
                        and head.get("sha") == observed_head_sha
                    ),
                    base_branch=(
                        str(base.get("ref") or "") if isinstance(base, dict) else None
                    ),
                    known_policy=required_check_policy,
                )
                settled_check_policy = check_evidence.get("requiredCheckPolicy")
                checks_active_for_review = check_evidence.get("activeForReview") is True
                checks_reported = check_evidence.get("reported")
                checks_complete = check_evidence["complete"]
                checks_passing = check_evidence["passing"]
                blockers.extend(check_evidence["blockers"])

            review_allowed_blockers = {"merge_conflict", "checks_failed"}
            if any(blocker.get("kind") == "checks_failed" for blocker in blockers) or (
                merge_conflicted and checks_reported is False
            ):
                # Known failures and conflicts without CI can admit repair
                # before checks finish, so required review must be observed now.
                review_allowed_blockers.add("checks_running")
            if pr_merged is not True and (
                (
                    review_required
                    and not any(
                        blocker.get("kind") not in review_allowed_blockers
                        for blocker in blockers
                    )
                )
                or (active_review and pr_open is True)
            ):
                if review_loop_enabled:
                    # The review loop makes every review request explicit and
                    # head-bound: with no active request the gate must open so
                    # the resolver can decide whether one is needed. With an
                    # active request only that request's own result counts.
                    if review_request:
                        review_evidence = await self._evaluate_requested_review(
                            client=client,
                            repo=repo,
                            pr_number=pr_number,
                            headers=headers,
                            review_request=review_request,
                            observed_head_sha=observed_head_sha,
                        )
                        if review_evidence["complete"] is True or any(
                            item.get("kind") == "automated_review_request_failed"
                            for item in review_evidence["blockers"]
                        ):
                            review_evidence = await self._revalidate_requested_review(
                                client=client,
                                repo=repo,
                                pr_number=pr_number,
                                headers=headers,
                                provider=review_request.get("provider"),
                                observed_head_sha=observed_head_sha,
                                evidence=review_evidence,
                            )
                        automated_review_complete = review_evidence["complete"]
                        automated_review_request_comment_id = review_evidence.get(
                            "requestCommentId"
                        )
                        automated_review_requested_at = review_evidence.get(
                            "requestedAt"
                        )
                        automated_review_requests = review_evidence.get("requests")
                        automated_review_completion_kind = review_evidence.get(
                            "completionKind"
                        )
                        automated_review_completion_id = review_evidence.get(
                            "completionId"
                        )
                        automated_review_completed_at = review_evidence.get(
                            "completedAt"
                        )
                        automated_review_request_failure = review_evidence.get("requestFailure")
                        automated_review_request_stale = bool(
                            review_evidence.get("stale")
                        )
                        blockers.extend(review_evidence["blockers"])
                else:
                    review_evidence = await self._evaluate_automated_review(
                        client=client,
                        repo=repo,
                        pr_number=pr_number,
                        headers=headers,
                    )
                    automated_review_complete = review_evidence["complete"]
                    blockers.extend(review_evidence["blockers"])

        return PullRequestReadinessResult(
            headSha=observed_head_sha or head_sha,
            baseSha=observed_base_sha,
            ready=not any(
                blocker.get("kind") != "merge_conflict" for blocker in blockers
            )
            and pr_merged is not True,
            pullRequestOpen=pr_open,
            pullRequestMerged=pr_merged,
            checksReported=checks_reported,
            checksActiveForReview=checks_active_for_review,
            checksComplete=checks_complete,
            checksPassing=checks_passing,
            automatedReviewComplete=automated_review_complete,
            automatedReviewRequestCommentId=automated_review_request_comment_id,
            automatedReviewRequestedAt=automated_review_requested_at,
            automatedReviewRequests=automated_review_requests,
            automatedReviewCompletionKind=automated_review_completion_kind,
            automatedReviewCompletionId=automated_review_completion_id,
            automatedReviewCompletedAt=automated_review_completed_at,
            automatedReviewRequestStale=automated_review_request_stale,
            automatedReviewRequestFailure=automated_review_request_failure,
            policyAllowed=True,
            blockers=blockers,
            requiredCheckPolicy=settled_check_policy,
        )

    async def _evaluate_github_checks(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        head_sha: str,
        headers: dict[str, str],
        base_branch: str | None = None,
        observe_active_ci: bool = False,
        known_policy: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from pr_resolver_core.github_checks import (
            has_active_head_ci,
            head_ci_reported,
            partition_commit_statuses,
            reconcile_check_runs,
        )

        blockers: list[dict[str, Any]] = []

        async def fetch_collection(url: str, field: str) -> dict[str, Any]:
            first = None
            items = []
            pages = 0
            while url:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                pages += 1
                data = response.json()
                if not isinstance(data, Mapping) or (
                    data.get(field) is not None
                    and not isinstance(data.get(field), list)
                ):
                    raise TypeError("Malformed GitHub collection evidence")
                if first is None:
                    first = data
                items.extend(data.get(field) or [])
                url = _capped_next_page(response, pages)
            return {**first, field: items}

        source = "commit status"
        try:
            status_data = await fetch_collection(
                f"https://api.github.com/repos/{repo}/commits/{head_sha}/status?per_page=100",
                "statuses",
            )
            commit_statuses = status_data.get("statuses") or []

            source = "check run"
            checks_data = await fetch_collection(
                f"https://api.github.com/repos/{repo}/commits/{head_sha}/check-runs?filter=latest&per_page=100",
                "check_runs",
            )
            check_runs = checks_data.get("check_runs") or []
        except GitHubCollectionIncomplete:
            return {
                "complete": None,
                "passing": None,
                "blockers": [_incomplete_evidence_blocker(source)],
            }
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403:
                accepted = str(
                    exc.response.headers.get("X-Accepted-GitHub-Permissions")
                    or exc.response.headers.get("x-accepted-github-permissions")
                    or ""
                ).lower()
                if "statuses=read" in accepted or "commit_statuses=read" in accepted:
                    return {
                        "complete": None,
                        "passing": None,
                        "blockers": [
                            self._permission_blocker(
                                response=exc.response,
                                evidence_source="commit_status",
                                missing_permission="Commit statuses: read",
                                summary=(
                                    "Commit status evidence unavailable; grant "
                                    "Commit statuses read."
                                ),
                            )
                        ],
                    }
                if "checks=read" in accepted:
                    return {
                        "complete": None,
                        "passing": None,
                        "blockers": [
                            self._permission_blocker(
                                response=exc.response,
                                evidence_source="checks",
                                missing_permission="Checks: read",
                                summary=(
                                    "Check run evidence unavailable; grant Checks read."
                                ),
                            )
                        ],
                    }
            return {
                "complete": None,
                "passing": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub check state could not be fetched "
                            f"(HTTP {exc.response.status_code})."
                        ),
                        "retryable": exc.response.status_code >= 500,
                        "source": "github",
                    }
                ],
            }
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            return {
                "complete": None,
                "passing": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub check state request failed: "
                            f"{exc.__class__.__name__}."
                        ),
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }

        required_contexts, required_check_policy = (
            await self._required_github_check_contexts(
                client=client,
                repo=repo,
                base_branch=base_branch,
                head_sha=head_sha,
                headers=headers,
                known_policy=known_policy,
            )
        )
        commit_statuses, advisory_statuses = partition_commit_statuses(
            commit_statuses, required_contexts
        )
        present = {str(run.get("name") or "") for run in check_runs} | {
            str(status.get("context") or "") for status in commit_statuses
        }
        missing_required = set(required_contexts or []) - present
        pending_runs = [
            run
            for run in check_runs
            if str(run.get("status") or "").lower() != "completed"
        ]
        failed_runs = [
            run
            for run in check_runs
            if str(run.get("conclusion") or "").lower()
            not in {"", "success", "neutral", "skipped"}
        ]
        status_pending = any(
            str(status.get("state") or "").lower() in {"pending", "expected"}
            for status in commit_statuses
        )
        status_failed = any(
            str(status.get("state") or "").lower() in {"failure", "error"}
            for status in commit_statuses
        )
        ci_reported = head_ci_reported(
            check_runs, commit_statuses, advisory_statuses, required_contexts
        )
        has_running_checks = (
            status_pending
            or bool(pending_runs)
            or bool(missing_required)
            or not ci_reported
        )
        has_failed_checks = status_failed or bool(failed_runs)

        active_for_review = False
        if (
            observe_active_ci
            and required_contexts is not None
            and pending_runs
            and not has_failed_checks
            and all(
                run.get("status") in {"queued", "in_progress", "completed"}
                and (
                    run.get("conclusion") in {"success", "neutral", "skipped"}
                    if run.get("status") == "completed"
                    else run.get("conclusion") in {None, ""}
                )
                for run in check_runs
            )
            and all(
                status.get("state") in {"pending", "success"}
                for status in commit_statuses
            )
        ):
            try:
                runs = await fetch_collection(
                    f"https://api.github.com/repos/{repo}/actions/runs?head_sha={quote(head_sha, safe='')}&per_page=100",
                    "workflow_runs",
                )
                observed_runs = runs.get("workflow_runs")
                if not isinstance(observed_runs, list) or not all(
                    isinstance(run, Mapping) for run in observed_runs
                ):
                    raise TypeError("Malformed workflow run evidence")
                applicable, identity = reconcile_check_runs(
                    check_runs,
                    observed_runs,
                    head_sha=head_sha,
                )
                active_for_review = (
                    not identity["strandedChecks"]
                    and not identity["unresolvedChecks"]
                    and has_active_head_ci(
                        applicable,
                        observed_runs,
                        head_sha=head_sha,
                        repository=repo,
                    )
                )
            except (httpx.HTTPError, TypeError, ValueError):
                # This optional timing proof never replaces the CI gate. An
                # unavailable Actions read leaves the ordinary wait in place.
                active_for_review = False

        if has_running_checks:
            blockers.append(
                {
                    "kind": "checks_running",
                    "summary": (
                        "Required checks are still running."
                        if ci_reported
                        else "No checks have reported for this head yet."
                    ),
                    "retryable": True,
                    "source": "github",
                }
            )
        if has_failed_checks:
            blockers.append(
                {
                    "kind": "checks_failed",
                    "summary": "One or more required checks failed.",
                    "retryable": False,
                    "source": "github",
                }
            )

        return {
            "reported": ci_reported,
            "activeForReview": active_for_review,
            "complete": not has_running_checks,
            "passing": not has_running_checks and not has_failed_checks,
            "blockers": blockers,
            "advisoryStatuses": advisory_statuses,
            "requiredCheckPolicy": required_check_policy,
        }

    async def _required_github_check_contexts(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        base_branch: str | None,
        head_sha: str,
        headers: dict[str, str],
        known_policy: Mapping[str, Any] | None = None,
    ) -> tuple[list[str] | None, dict[str, Any] | None]:
        """Return required contexts and, when settled, the policy to carry.

        A carried policy for the same head and base replaces the three
        protection reads. Only answers GitHub settled (a body, or a denial that
        is not a rate limit) are carried; an outage or throttle is re-read.
        """
        from urllib.parse import quote

        from pr_resolver_core.github_checks import required_check_contexts

        if not base_branch:
            return None, None
        known_contexts = (
            known_policy.get("contexts") if isinstance(known_policy, Mapping) else ()
        )
        if (
            isinstance(known_policy, Mapping)
            and known_policy.get("headSha") == head_sha
            and known_policy.get("baseRef") == base_branch
            and "contexts" in known_policy
            and (
                known_contexts is None
                or (
                    isinstance(known_contexts, list)
                    and all(isinstance(name, str) for name in known_contexts)
                )
            )
        ):
            contexts = None if known_contexts is None else list(known_contexts)
            return contexts, {
                "headSha": head_sha,
                "baseRef": base_branch,
                "contexts": contexts,
            }
        branch = quote(base_branch, safe="")
        settled = True

        async def optional_read(path: str):
            nonlocal settled
            try:
                response = await client.get(
                    f"https://api.github.com/repos/{repo}/{path}", headers=headers
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {
                    401,
                    403,
                    404,
                } or self._github_rate_limit_event(exc.response):
                    settled = False
                return None
            except (httpx.HTTPError, ValueError):
                settled = False
                return None

        branch_data = await optional_read(f"branches/{branch}")
        if isinstance(branch_data, Mapping) and branch_data.get("protected") is False:
            contexts = required_check_contexts(branch_data, None, None)
        else:
            protection = await optional_read(f"branches/{branch}/protection")
            rules = await optional_read(f"rules/branches/{branch}")
            contexts = required_check_contexts(branch_data, protection, rules)
        policy = (
            {"headSha": head_sha, "baseRef": base_branch, "contexts": contexts}
            if settled
            else None
        )
        return contexts, policy

    def _review_evidence_read_failure(
        self, exc: Exception, *, source: str
    ) -> dict[str, Any]:
        if source == "request_identity":
            return {
                "kind": "external_state_unavailable",
                "summary": "The review request timestamp or identity could not be corroborated with its exact GitHub comment.",
                "retryable": False,
                "source": "github",
                "evidenceSource": source,
            }
        if isinstance(exc, GitHubCollectionIncomplete):
            return _incomplete_evidence_blocker(source)
        status = (
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        )
        rate_limit = (
            self._github_rate_limit_event(exc.response)
            if isinstance(exc, httpx.HTTPStatusError)
            else None
        )
        if source == "issue_reactions" and status == 403 and rate_limit is None:
            return {
                **self._permission_blocker(
                    response=exc.response,
                    evidence_source=source,
                    missing_permission="Issues: read",
                    summary="Requested review reaction evidence is denied by the selected GitHub connection (HTTP 403).",
                ),
                "kind": "policy_denied",
            }
        if status in {401, 403} and rate_limit is None:
            return {
                "kind": "policy_denied",
                "summary": f"GitHub {source} access is denied (HTTP {status}).",
                "retryable": False,
                "source": "github",
                "evidenceSource": source,
            }
        return {
            "kind": "external_state_unavailable",
            "summary": f"GitHub {source} evidence is unavailable"
            + (f" (HTTP {status})." if status else " or malformed."),
            "retryable": (
                (status >= 500 or rate_limit is not None)
                if status is not None
                else isinstance(exc, httpx.TransportError)
            ),
            "source": "github",
            "evidenceSource": source,
            **({"providerFailure": rate_limit.to_metadata()} if rate_limit else {}),
        }

    @staticmethod
    def _select_review_evidence_blocker(
        blockers: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if not blockers:
            return None
        chosen = max(
            blockers,
            key=lambda item: (
                bool(item["retryable"]),
                bool(item.get("providerFailure")),
                item["kind"] == "policy_denied",
            ),
        )
        return {
            **chosen,
            "summary": " ".join(dict.fromkeys(item["summary"] for item in blockers)),
        }

    @staticmethod
    def _corroborate_review_request(
        provider: Any,
        comments: Sequence[Mapping[str, Any]],
        *,
        request_comment_id: Any,
        requested_at: Any,
        head_sha: str,
    ):
        """Resolve retained request evidence without overriding an observed fact."""

        retained = latest_review_request(
            provider,
            [
                {
                    "id": request_comment_id,
                    "body": provider.command,
                    "created_at": requested_at,
                }
            ],
            head_sha=head_sha,
        )
        comment_id = str(request_comment_id or "").strip()
        exact = [
            comment
            for comment in comments
            if comment_id.isascii()
            and comment_id.isdecimal()
            and int(comment_id) > 0
            and str(comment.get("id")) == comment_id
        ]
        observed = [
            latest_review_request(provider, [comment], head_sha=head_sha)
            for comment in exact
        ]
        if any(item is None for item in observed) or any(
            item.created_at != observed[0].created_at for item in observed
        ):
            raise ValueError(
                "The exact review request has invalid or conflicting identity evidence"
            )
        if observed:
            if retained is not None and retained.created_at != observed[0].created_at:
                raise ValueError(
                    "The retained review request timestamp conflicts with GitHub"
                )
            return observed[0]
        if retained is None:
            raise ValueError("The active review request timestamp could not be established")
        # A proven retained receipt still binds historical requests whose
        # comment is no longer present. Missing times require the exact comment.
        return retained

    async def _revalidate_requested_review(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
        provider: Any,
        observed_head_sha: str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]:
        """Accept a result only while its request and open PR still agree."""

        invalidated = {
            **evidence,
            "completionKind": None,
            "completionId": None,
            "completedAt": None,
            "requestFailure": None,
        }
        source = "request_comments"
        try:
            comments = await self._fetch_request_review_comments(
                client=client, repo=repo, pr_number=pr_number, headers=headers
            )
            record = automated_review_provider_or_raise(provider)
            source = "request_identity"
            anchor = self._corroborate_review_request(
                record,
                comments,
                request_comment_id=evidence.get("requestCommentId"),
                requested_at=evidence.get("requestedAt"),
                head_sha=observed_head_sha,
            )
            selected = latest_review_request(
                record,
                [anchor.comment, *comments],
                head_sha=observed_head_sha,
                not_before=anchor.created_at,
            )
            if selected is None:
                raise ValueError("The selected review request is unavailable")
            source = "pull_request"
            response = await client.get(
                f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                headers=headers,
            )
            response.raise_for_status()
            current = response.json()
            if (
                not isinstance(current, dict)
                or not isinstance(current.get("head"), dict)
                or not current["head"].get("sha")
                or current.get("state") not in {"open", "closed"}
            ):
                raise TypeError("GitHub pull request head or state is unavailable")
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            return {
                **invalidated,
                "complete": None,
                "blockers": [self._review_evidence_read_failure(exc, source=source)],
            }
        stale = (
            current["head"]["sha"] != observed_head_sha
            or current["state"] != "open"
            or current.get("merged") is True
        )
        superseded = str(selected.comment.get("id")) != str(
            evidence.get("requestCommentId")
        ) or selected.created_at != _parse_github_timestamp(evidence.get("requestedAt"))
        refused = any(
            item.get("kind") == "automated_review_request_failed"
            for item in evidence["blockers"]
        )
        reply_changed = False
        if refused or evidence.get("completionKind") == "issue_comment":
            reply = latest_review_reply(
                record,
                comments,
                requested_at=selected.created_at,
                head_sha=observed_head_sha,
                request_comment_id=selected.comment.get("id"),
            )
            reply_changed = (
                reply is None
                or str(reply.comment.get("id"))
                != str(
                    (evidence.get("requestFailure") or {}).get("id")
                    if refused
                    else evidence.get("completionId")
                )
                or bool(reply.failure_class) != refused
            )
        if not stale and not superseded and not reply_changed:
            return evidence
        return {
            **invalidated,
            **(
                {
                    "requestCommentId": selected.comment.get("id"),
                    "requestedAt": selected.comment.get("created_at"),
                }
                if not stale
                else {}
            ),
            "complete": False,
            "stale": stale,
            "blockers": [
                {
                    "kind": "automated_review_pending",
                    "summary": (
                        "Pull request changed during review evidence collection."
                        if stale
                        else (
                            "A newer review request requires a fresh observation."
                            if superseded
                            else "The provider reply changed during evidence collection."
                        )
                    ),
                    "retryable": True,
                    "source": "github",
                }
            ],
        }

    async def _evaluate_requested_review(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
        review_request: Mapping[str, Any],
        observed_head_sha: str,
    ) -> dict[str, Any]:
        """Decide whether *this* request's result has arrived.

        A result counts only when the head is still the requested SHA, the
        author is the configured provider identity, the result happened after
        the request, and a submitted review names the requested commit whenever
        GitHub supplies a commit id.  No older review or reaction is a fallback.
        """

        pending: dict[str, Any] = {
            "complete": False,
            "completionKind": None,
            "completionId": None,
            "completedAt": None,
            "stale": False,
            "blockers": [
                {
                    "kind": "automated_review_pending",
                    "summary": "Requested automated review has not completed.",
                    "retryable": True,
                    "source": "github",
                }
            ],
        }
        try:
            record = automated_review_provider_or_raise(review_request.get("provider"))
        except ValueError:
            return {
                **pending,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "Automated review request names an unsupported provider."
                        ),
                        "retryable": False,
                        "source": "policy",
                    }
                ],
            }

        requested_head_sha = str(review_request.get("headSha") or "").strip()
        if not requested_head_sha or not observed_head_sha:
            return {
                **pending,
                "complete": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": "Review completion requires an observed and requested head SHA.",
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }
        if requested_head_sha != observed_head_sha:
            return {
                **pending,
                "stale": True,
                "blockers": [
                    {
                        "kind": "automated_review_pending",
                        "summary": (
                            "Pull request head changed while waiting for the "
                            "requested automated review."
                        ),
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }

        reviews: list[Any] = []
        review_blocker = None
        review_url: str | None = (
            f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews?per_page=100"
        )
        pages = 0
        try:
            while review_url:
                response = await client.get(review_url, headers=headers)
                response.raise_for_status()
                pages += 1
                page = response.json()
                if not isinstance(page, list) or any(
                    not isinstance(item, dict) for item in page
                ):
                    raise TypeError("GitHub review collection is malformed")
                reviews.extend(page)
                review_url = _capped_next_page(response, pages)
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            review_blocker = self._review_evidence_read_failure(exc, source="reviews")
        try:
            comments = await self._fetch_request_review_comments(
                client=client, repo=repo, pr_number=pr_number, headers=headers
            )
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            return {
                **pending,
                "complete": None,
                "blockers": [
                    self._review_evidence_read_failure(exc, source="request_comments")
                ],
            }
        try:
            anchor = self._corroborate_review_request(
                record,
                comments,
                request_comment_id=review_request.get("requestCommentId"),
                requested_at=review_request.get("requestedAt"),
                head_sha=requested_head_sha,
            )
            # Every identifiable request from the active receipt onward
            # consumes a cycle, including requests superseded between polls.
            requests = review_requests_after(
                record,
                [anchor.comment, *comments],
                head_sha=requested_head_sha,
                request_comment_id=anchor.comment.get("id"),
                requested_at=anchor.created_at,
            )
        except ValueError as exc:
            return {
                **pending,
                "complete": None,
                "blockers": [
                    self._review_evidence_read_failure(exc, source="request_identity")
                ],
            }
        request = latest_review_request(
            record,
            [anchor.comment, *comments],
            head_sha=requested_head_sha,
            not_before=anchor.created_at,
        )
        requested_at = request.created_at
        request_comment_id = request.comment.get("id")
        request_evidence = {
            "requests": [
                {
                    "requestCommentId": int(item.comment["id"]),
                    "requestedAt": item.comment["created_at"],
                }
                for item in requests
            ],
            "requestCommentId": request_comment_id,
            "requestedAt": (
                request.comment.get("created_at")
                if request is not None
                else review_request.get("requestedAt")
            ),
        }
        pending.update(request_evidence)

        for review in reviews:
            if not isinstance(review, dict):
                continue
            user = review.get("user") if isinstance(review.get("user"), dict) else {}
            if normalize_reviewer_login(user.get("login")) not in record.reviewer_logins:
                continue
            submitted_at = _parse_github_timestamp(review.get("submitted_at"))
            if str(review.get("state") or "").upper() not in {
                "APPROVED",
                "COMMENTED",
                "CHANGES_REQUESTED",
            }:
                continue
            if submitted_at is None:
                continue
            if requested_at is not None and (
                submitted_at is None or submitted_at <= requested_at
            ):
                continue
            commit_id = str(review.get("commit_id") or "").strip()
            if commit_id and requested_head_sha and commit_id != requested_head_sha:
                continue
            return {
                **request_evidence,
                "complete": True,
                "completionKind": "review",
                "completionId": review.get("id"),
                "completedAt": str(review.get("submitted_at") or "") or None,
                "stale": False,
                "blockers": [],
            }

        reaction, reaction_blocker = await self._find_request_clean_review_reaction(
            client=client,
            repo=repo,
            pr_number=pr_number,
            headers=headers,
            provider=record,
            request_comment_id=request_comment_id,
            requested_at=requested_at,
        )
        if reaction is not None:
            return {
                **request_evidence,
                "complete": True,
                "completionKind": "reaction",
                "completionId": reaction.get("id"),
                "completedAt": str(reaction.get("created_at") or "") or None,
                "stale": False,
                "blockers": [],
            }

        reply = latest_review_reply(
            record,
            comments,
            requested_at=requested_at,
            head_sha=requested_head_sha,
            request_comment_id=request_comment_id,
        )
        if reply is not None and not reply.failure_class:
            return {
                **request_evidence,
                "complete": True,
                "completionKind": "issue_comment",
                "completionId": reply.comment.get("id"),
                "completedAt": reply.comment.get("created_at"),
                "stale": False,
                "blockers": [],
            }
        unavailable = [
            item for item in (review_blocker, reaction_blocker) if item is not None
        ]
        if unavailable:
            blocker = self._select_review_evidence_blocker(unavailable)
            return {**pending, "complete": None, "blockers": [blocker]}
        provider_failure = (
            build_provider_failure_event(provider_error_class=reply.failure_class)
            if reply is not None
            else None
        )
        if provider_failure is not None:
            failure_id = reply.comment.get("id")
            if (
                not isinstance(failure_id, int)
                or isinstance(failure_id, bool)
                or failure_id <= 0
            ):
                return {
                    **pending,
                    "complete": None,
                    "blockers": [
                        self._review_evidence_read_failure(
                            ValueError("Provider refusal identity is unavailable"),
                            source="review_reply",
                        )
                    ],
                }
            summary = "Automated review provider failed to process the request."
            if provider_failure.provider_error_class == PROVIDER_ERROR_CLASS_RATE_LIMIT:
                summary = (
                    "Automated review provider usage is unavailable because its "
                    "rate or usage limit was reached; retry after provider quota "
                    "resets."
                )
            return {
                **pending,
                "complete": None,
                "requestFailure": {
                    "kind": "issue_comment",
                    "id": failure_id,
                    "failedAt": reply.comment.get("created_at"),
                    "providerErrorClass": reply.failure_class,
                },
                "blockers": [
                    {
                        "kind": "automated_review_request_failed",
                        "summary": summary,
                        "retryable": False,
                        "source": record.provider,
                        "providerFailure": provider_failure.to_metadata(),
                    }
                ],
            }
        return pending

    async def _fetch_request_review_comments(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
    ) -> list[Any]:
        """Fetch the complete request/reply inventory before accepting evidence."""

        comments_url: str | None = (
            f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
            "?per_page=100"
        )
        comments: list[Any] = []
        pages = 0
        while comments_url:
            response = await client.get(comments_url, headers=headers)
            response.raise_for_status()
            pages += 1
            page = response.json()
            if not isinstance(page, list) or any(
                not isinstance(item, dict) for item in page
            ):
                raise TypeError("GitHub issue comment collection is malformed")
            comments.extend(page)
            comments_url = _capped_next_page(response, pages)
        return comments

    async def _find_request_clean_review_reaction(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
        provider: Any,
        request_comment_id: Any,
        requested_at: datetime | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Retain permission denial while the caller checks other review evidence."""

        def _matches(reaction: Any, *, enforce_not_before: bool) -> bool:
            if not isinstance(reaction, dict):
                return False
            user = reaction.get("user") if isinstance(reaction.get("user"), dict) else {}
            if (
                normalize_reviewer_login(user.get("login"))
                not in provider.reviewer_logins
            ):
                return False
            if str(reaction.get("content") or "") not in provider.clean_review_reactions:
                return False
            if not enforce_not_before or requested_at is None:
                return True
            created_at = _parse_github_timestamp(reaction.get("created_at"))
            return created_at is not None and created_at > requested_at

        urls: list[tuple[str, bool]] = []
        comment_id = str(request_comment_id or "").strip()
        if comment_id:
            # Preferred: the reaction is attached to the exact request comment.
            urls.append(
                (
                    "https://api.github.com/repos/"
                    f"{repo}/issues/comments/{comment_id}/reactions?per_page=100",
                    False,
                )
            )
        # Fallback: a PR-level reaction created after the request while the head
        # is unchanged (the caller already rejected stale heads).
        urls.append(
            (
                f"https://api.github.com/repos/{repo}/issues/{pr_number}/reactions"
                "?per_page=100",
                True,
            )
        )
        read_blockers = []
        for url, enforce_not_before in urls:
            pages = 0
            try:
                while url:
                    response = await client.get(url, headers=headers)
                    response.raise_for_status()
                    pages += 1
                    reactions = response.json()
                    if not isinstance(reactions, list) or any(
                        not isinstance(item, dict) for item in reactions
                    ):
                        raise TypeError("GitHub reaction collection is malformed")
                    for reaction in reactions:
                        if _matches(reaction, enforce_not_before=enforce_not_before):
                            return reaction, None
                    url = _capped_next_page(response, pages)
            except (httpx.HTTPError, TypeError, ValueError) as exc:
                read_blockers.append(
                    self._review_evidence_read_failure(exc, source="issue_reactions")
                )
        # Another route may recover and prove completion even if one endpoint
        # is permanently denied. Exhaust every qualified alternative first.
        return None, self._select_review_evidence_blocker(read_blockers)

    async def _evaluate_automated_review(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        try:
            response = await client.get(
                f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews",
                headers=headers,
            )
            response.raise_for_status()
            reviews = response.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403:
                accepted = str(
                    exc.response.headers.get("X-Accepted-GitHub-Permissions")
                    or exc.response.headers.get("x-accepted-github-permissions")
                    or ""
                ).lower()
                if "issues=read" in accepted:
                    return {
                        "complete": None,
                        "blockers": [
                            self._permission_blocker(
                                response=exc.response,
                                evidence_source="issue_reactions",
                                missing_permission="Issues: read",
                                summary=(
                                    "Reaction evidence unavailable; grant Issues "
                                    "read or disable reaction fallback."
                                ),
                            )
                        ],
                    }
            return {
                "complete": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub review state could not be fetched "
                            f"(HTTP {exc.response.status_code})."
                        ),
                        "retryable": exc.response.status_code >= 500,
                        "source": "github",
                    }
                ],
            }
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            return {
                "complete": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub review state request failed: "
                            f"{exc.__class__.__name__}."
                        ),
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }

        latest_review_states: dict[str, tuple[str, bool]] = {}
        review_items = [
            (str(review.get("submitted_at") or ""), index, review)
            for index, review in enumerate(reviews)
            if isinstance(review, dict)
        ]
        for _submitted_at, index, review in sorted(review_items):
            user = review.get("user") if isinstance(review.get("user"), dict) else {}
            reviewer = str(user.get("login") or review.get("user") or index)
            latest_review_states[reviewer] = (
                str(review.get("state") or "").upper(),
                self._is_trusted_automation_reviewer(reviewer, user),
            )

        review_completed = any(
            state == "APPROVED" or (state == "COMMENTED" and trusted_automation)
            for state, trusted_automation in latest_review_states.values()
        )
        changes_requested = any(
            state == "CHANGES_REQUESTED"
            for state, _trusted_automation in latest_review_states.values()
        )
        if review_completed and not changes_requested:
            return {"complete": True, "blockers": []}
        if changes_requested:
            return {
                "complete": False,
                "blockers": [
                    {
                        "kind": "automated_review_pending",
                        "summary": "Automated review has requested changes.",
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }
        reaction_evidence = await self._evaluate_codex_review_reaction(
            client=client,
            repo=repo,
            pr_number=pr_number,
            headers=headers,
        )
        if reaction_evidence["complete"]:
            return reaction_evidence
        if reaction_evidence["blockers"]:
            return reaction_evidence
        return {
            "complete": False,
            "blockers": [
                {
                    "kind": "automated_review_pending",
                    "summary": "Automated review has not completed.",
                    "retryable": True,
                    "source": "github",
                }
            ],
        }

    async def _evaluate_codex_review_reaction(
        self,
        *,
        client: httpx.AsyncClient,
        repo: str,
        pr_number: int,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        reaction_url = (
            f"https://api.github.com/repos/{repo}/issues/{pr_number}/reactions"
            "?per_page=100"
        )
        pages = 0
        try:
            while reaction_url:
                response = await client.get(reaction_url, headers=headers)
                response.raise_for_status()
                pages += 1
                reactions = response.json()
                for reaction in reactions:
                    if not isinstance(reaction, dict):
                        continue
                    user = (
                        reaction.get("user")
                        if isinstance(reaction.get("user"), dict)
                        else {}
                    )
                    reviewer = str(user.get("login") or "")
                    if (
                        str(reaction.get("content") or "") == "+1"
                        and self._is_codex_connector_reviewer(reviewer)
                    ):
                        return {"complete": True, "blockers": []}
                reaction_url = _capped_next_page(response, pages)
        except GitHubCollectionIncomplete:
            return {
                "complete": None,
                "blockers": [_incomplete_evidence_blocker("review reaction")],
            }
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403:
                return {
                    "complete": None,
                    "blockers": [
                        self._permission_blocker(
                            response=exc.response,
                            evidence_source="issue_reactions",
                            missing_permission="Issues: read",
                            summary=(
                                "Reaction evidence unavailable; grant Issues "
                                "read or disable reaction fallback."
                            ),
                        )
                    ],
                }
            return {
                "complete": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub review reaction state could not be fetched "
                            f"(HTTP {exc.response.status_code})."
                        ),
                        "retryable": exc.response.status_code >= 500,
                        "source": "github",
                    }
                ],
            }
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            return {
                "complete": None,
                "blockers": [
                    {
                        "kind": "external_state_unavailable",
                        "summary": (
                            "GitHub review reaction state request failed: "
                            f"{exc.__class__.__name__}."
                        ),
                        "retryable": True,
                        "source": "github",
                    }
                ],
            }
        return {"complete": False, "blockers": []}

    @staticmethod
    def _is_codex_connector_reviewer(reviewer: str) -> bool:
        login = reviewer.strip().lower()
        if login.endswith("[bot]"):
            login = login[: -len("[bot]")]
        return login == "chatgpt-codex-connector"

    @staticmethod
    def _is_trusted_automation_reviewer(
        reviewer: str,
        user: Mapping[str, Any],
    ) -> bool:
        login = reviewer.strip().lower()
        user_type = str(user.get("type") or "").strip().lower()
        return (
            user_type == "bot"
            or login.endswith("[bot]")
            or login
            in {
                "chatgpt-codex-connector",
                "gemini-code-assist",
                "github-actions",
            }
        )

    # -- issue lifecycle label boundary -----------------------------------

    async def check_issue_label_readiness(
        self,
        *,
        repo: str,
        issue_number: int,
        required_labels: list[str],
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Check label existence and effective issue permissions before claiming work.

        Reuses the repository label path: missing canonical labels are reported
        with an actionable readiness failure instead of being silently treated
        as a successful claim. Never broadens credentials.
        """
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ready": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("check issue labels"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                issue_response = await client.get(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}",
                    headers=headers,
                )
                issue_response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ready",
                    operation="Issue read",
                    target=f" for {repo}#{issue_number}",
                    fallback="read_failed",
                    denied_statuses=frozenset({403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ready": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Issue read result unknown: {exc.__class__.__name__}.",
                }
            missing: list[str] = []
            for label in required_labels:
                try:
                    label_response = await client.get(
                        f"https://api.github.com/repos/{repo}/labels/{label}",
                        headers=headers,
                    )
                    label_response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        missing.append(label)
                    else:
                        return self._issue_http_failure(
                            exc.response,
                            flag="ready",
                            operation="Label check",
                            target=f" for {label}",
                            fallback="read_failed",
                            denied_statuses=frozenset({403}),
                        )
                except (httpx.TransportError, httpx.TimeoutException) as exc:
                    return {
                        "ready": False,
                        "reasonCode": "outcome_unknown",
                        "summary": f"Label check result unknown: {exc.__class__.__name__}.",
                    }
        if missing:
            return {
                "ready": False,
                "reasonCode": "missing_labels",
                "missingLabels": missing,
                "summary": (
                    "Required lifecycle labels are missing in "
                    f"{repo}: {', '.join(missing)}. Create them with authorized "
                    "scope before claiming work."
                ),
            }
        return {"ready": True, "reasonCode": "ready", "summary": "Issue labels and permissions are ready."}

    async def ensure_lifecycle_label(
        self,
        *,
        repo: str,
        label: str,
        color: str = "0e8a16",
        description: str = "",
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Create one missing canonical label with authorized scope only."""
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ready": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("create issue labels"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.post(
                    f"https://api.github.com/repos/{repo}/labels",
                    headers=headers,
                    json={
                        "name": label,
                        "color": color,
                        **({"description": description} if description else {}),
                    },
                )
                response.raise_for_status()
                return {"ready": True, "reasonCode": "created", "summary": f"Created label {label} in {repo}."}
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 422:
                    return {"ready": True, "reasonCode": "already_exists", "summary": f"Label {label} already exists in {repo}."}
                return self._issue_http_failure(
                    exc.response,
                    flag="ready",
                    operation="Label creation",
                    target=f" for {label}",
                    fallback="create_failed",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ready": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Label creation result unknown: {exc.__class__.__name__}.",
                }

    async def add_issue_labels(
        self,
        *,
        repo: str,
        issue_number: int,
        labels: list[str],
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Add labels without replacing the complete issue label set."""
        if not labels:
            return {"ok": True, "reasonCode": "noop", "summary": "No labels to add."}
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("add issue labels"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.post(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}/labels",
                    headers=headers,
                    json={"labels": labels},
                )
                response.raise_for_status()
                return {"ok": True, "reasonCode": "added", "summary": f"Added {', '.join(labels)}.", "labels": response.json()}
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Label add",
                    fallback="add_failed",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Label add result unknown: {exc.__class__.__name__}.",
                }

    async def remove_issue_label(
        self,
        *,
        repo: str,
        issue_number: int,
        label: str,
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Remove one label without touching unrelated labels."""
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("remove issue labels"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.delete(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}/labels/{label}",
                    headers=headers,
                )
                response.raise_for_status()
                return {"ok": True, "reasonCode": "removed", "summary": f"Removed {label}."}
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    return {"ok": True, "reasonCode": "already_absent", "summary": f"Label {label} already absent."}
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Label remove",
                    fallback="remove_failed",
                    denied_statuses=frozenset({401, 403}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Label remove result unknown: {exc.__class__.__name__}.",
                }

    async def get_issue(
        self,
        *,
        repo: str,
        issue_number: int,
        github_token: str | None = None,
        admitted_workflow_id: str | None = None,
    ) -> dict[str, Any]:
        """Read one issue; an unreadable issue is unknown, never absent."""
        if admitted_workflow_id is not None:
            headers, resolution_error = await self._operation_headers(
                github_token, repo=repo, admitted_workflow_id=admitted_workflow_id,
                operation="read", action="read issue prerequisites",
            )
        else:
            token, resolution_error = await self.resolve_github_token(
                github_token, repo=repo, operations=ISSUE_OPERATIONS,
            )
            headers = self._github_headers(token) if token else None
        if not headers:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error
                or self._missing_auth_summary("read issues"),
            }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.get(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}",
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Issue read",
                    target=f" for {repo}#{issue_number}",
                    fallback="outcome_unknown",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException, ValueError) as exc:
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Issue read result unknown: {exc.__class__.__name__}.",
                }
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "reasonCode": "outcome_unknown",
                "summary": "Issue read returned malformed evidence.",
            }
        return {"ok": True, "reasonCode": "read", "issue": payload}

    async def read_issue_merge_closure(
        self, *, repo: str, issue_number: int, pr_number: int, merge_sha: str,
    ) -> dict[str, Any]:
        """Recognize only the issue's latest closure by the confirmed PR/commit.

        The presence of a closing directive or a closed label is not attribution.
        A manual closure, superseding close, unreadable timeline or hold is not
        repair authority. GitHub's last filtered timeline event supplies this
        fact without a bounded history scan that could miss a later event.
        """
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or issue_number <= 0 or pr_number <= 0
            or not re.fullmatch(r"[0-9a-fA-F]{40}", merge_sha)
        ):
            raise ValueError("Native closure reconciliation requires exact issue and merge identities")
        token, _ = await self.resolve_github_token(repo=repo, operations=ISSUE_OPERATIONS)
        if not token:
            return {"ok": False, "reasonCode": "auth_unavailable"}
        owner, name = repo.split("/", 1)
        query = """query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) { issue(number: $number) {
            number repository { nameWithOwner } state stateReason viewerCanReopen
            labels(first: 100) { nodes { name } pageInfo { hasNextPage } }
            timelineItems(last: 1, itemTypes: [CLOSED_EVENT, REOPENED_EVENT]) {
              nodes { __typename ... on ClosedEvent { id stateReason closer {
                __typename
                ... on PullRequest { number repository { nameWithOwner } mergeCommit { oid } }
                ... on Commit { oid repository { nameWithOwner } }
              } } }
            }
          } }
        }"""
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                response = await client.post(
                    "https://api.github.com/graphql", headers=self._github_headers(token),
                    json={"query": query, "variables": {"owner": owner, "name": name, "number": issue_number}},
                )
                response.raise_for_status()
                data = response.json()
            if data.get("errors"):
                raise ValueError("Issue closure query returned partial data")
            issue = data["data"]["repository"]["issue"]
            if (
                issue["number"] != issue_number
                or issue["repository"]["nameWithOwner"].casefold() != repo.casefold()
                or issue["labels"]["pageInfo"]["hasNextPage"] is not False
            ):
                raise ValueError("Issue identity or labels are not completely readable")
            labels = {label["name"].strip().casefold() for label in issue["labels"]["nodes"]}
            if (
                "manual-only" in labels
                or {label for label in labels if label.startswith("status:")} != {"status: code-review"}
            ):
                return {"ok": False, "reasonCode": "issue_held_or_lifecycle_changed"}
            if issue["state"] == "OPEN":
                return {"ok": True, "reasonCode": "already_open"}
            if (
                issue["state"] != "CLOSED" or issue["stateReason"] != "COMPLETED"
                or issue["viewerCanReopen"] is not True
            ):
                return {"ok": False, "reasonCode": "independent_closure"}
            events = issue["timelineItems"]["nodes"]
            if len(events) != 1:
                return {"ok": False, "reasonCode": "closure_unattributed"}
            event = events[0]
            if event["__typename"] != "ClosedEvent" or event["stateReason"] != "COMPLETED":
                return {"ok": False, "reasonCode": "closure_unattributed"}
            closer = event.get("closer") or {}
            repository = closer.get("repository") or {}
            exact_repository = str(repository.get("nameWithOwner") or "").casefold() == repo.casefold()
            exact_merge = (
                closer.get("__typename") == "PullRequest"
                and closer.get("number") == pr_number
                and (closer.get("mergeCommit") or {}).get("oid") == merge_sha
            ) or (
                closer.get("__typename") == "Commit" and closer.get("oid") == merge_sha
            )
            if not exact_repository or not exact_merge or not event.get("id"):
                return {"ok": False, "reasonCode": "closure_unattributed"}
            return {"ok": True, "reasonCode": "native_merge_closure", "closureEventId": event["id"]}
        except (httpx.HTTPError, KeyError, TypeError, AttributeError, ValueError):
            return {"ok": False, "reasonCode": "closure_evidence_unavailable"}

    async def reopen_issue_closed_by_merge(
        self, *, repo: str, issue_number: int, pr_number: int, merge_sha: str,
        expected_closure_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Recheck attribution immediately, reopen, then reconcile uncertain effects."""
        observed = await self.read_issue_merge_closure(
            repo=repo, issue_number=issue_number, pr_number=pr_number, merge_sha=merge_sha,
        )
        if not observed.get("ok") or observed.get("reasonCode") == "already_open":
            return observed
        if expected_closure_event_id and observed.get("closureEventId") != expected_closure_event_id:
            return {"ok": False, "reasonCode": "closure_changed"}
        token, _ = await self.resolve_github_token(repo=repo, operations=ISSUE_OPERATIONS)
        if not token:
            return {"ok": False, "reasonCode": "auth_unavailable"}
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                response = await client.patch(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}",
                    headers=self._github_headers(token), json={"state": "open"},
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401, 403, 404, 422}:
                return {"ok": False, "reasonCode": "reopen_denied"}
        except httpx.TransportError:
            pass  # A lost response is reconciled, never retried blind.
        confirmed = await self.read_issue_merge_closure(
            repo=repo, issue_number=issue_number, pr_number=pr_number, merge_sha=merge_sha,
        )
        if confirmed.get("reasonCode") == "already_open":
            return {"ok": True, "reasonCode": "open_confirmed", "closureEventId": observed["closureEventId"]}
        return {"ok": False, "reasonCode": "reopen_unconfirmed"}

    async def close_issue(
        self,
        *,
        repo: str,
        issue_number: int,
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Close an issue without touching its labels."""
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("close issue"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.patch(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}",
                    headers=headers,
                    json={"state": "closed"},
                )
                response.raise_for_status()
                return {
                    "ok": True,
                    "reasonCode": "closed",
                    "summary": f"Closed {repo}#{issue_number}.",
                }
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Issue close",
                    fallback="close_failed",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Issue close result unknown: {exc.__class__.__name__}.",
                }

    async def issue_claim_actor(self, *, repo: str) -> dict[str, Any]:
        """Resolve the authenticated poster before persisting an issue claim.

        A user token names its account through ``GET /user``. An App
        installation token cannot read that endpoint; its comments are posted
        by the App's bot account, which GraphQL reports as the viewer.
        """
        token, error = await self.resolve_github_token(
            repo=repo, operations=ISSUE_OPERATIONS
        )
        if not token:
            return {"ok": False, "reasonCode": "auth_unavailable", "summary": error}
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.get(
                    "https://api.github.com/user", headers=headers
                )
                if response.status_code == 403:
                    actor = await self._installation_bot_account(client, headers)
                else:
                    response.raise_for_status()
                    actor = response.json()
            except (httpx.HTTPError, ValueError):
                return {"ok": False, "reasonCode": "claim_actor_unavailable"}
        if not isinstance(actor, dict) or not actor.get("id"):
            return {"ok": False, "reasonCode": "claim_actor_unavailable"}
        return {"ok": True, "actorId": str(actor["id"])}

    @staticmethod
    async def _installation_bot_account(
        client: httpx.AsyncClient, headers: Mapping[str, str], *, api_base: str = "https://api.github.com"
    ) -> Any:
        """The ``[bot]`` account an installation token acts as, or ``None``."""
        response = await client.post(
            (f"{api_base.removesuffix('/api/v3')}/api/graphql" if api_base.endswith("/api/v3") else f"{api_base}/graphql"),
            headers=headers,
            json={"query": "query { viewer { login } }"},
        )
        response.raise_for_status()
        payload = response.json()
        viewer = (
            (payload.get("data") or {}).get("viewer")
            if isinstance(payload, dict)
            else None
        )
        login = viewer.get("login") if isinstance(viewer, dict) else None
        if not isinstance(login, str) or not login.endswith("[bot]"):
            return None
        response = await client.get(
            f"{api_base}/users/{login}", headers=headers
        )
        response.raise_for_status()
        account = response.json()
        if (
            not isinstance(account, dict)
            or account.get("type") != "Bot"
            or account.get("login") != login
        ):
            return None
        return account

    async def list_issue_comments(
        self,
        *,
        repo: str,
        issue_number: int,
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """List GitHub-visible issue comments for attempt-handoff reads.

        Bounded to five pages of 100 comments. An unreadable page returns
        ``outcome_unknown`` (transport loss or malformed payload) or
        ``rate_limited`` instead of an empty list: callers must never
        interpret unreadable comments as no owner. A full final page exhausts the bounded budget
        with newer comments possibly unread, so it returns an explicit
        ``incomplete_evidence`` failure rather than a truncated list reported
        as complete.
        """
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("list issue comments"),
            }
        headers = self._github_headers(token)
        comments: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for page in range(1, 6):
                try:
                    response = await client.get(
                        f"https://api.github.com/repos/{repo}/issues/{issue_number}/comments",
                        headers=headers,
                        params={"per_page": 100, "page": page, "sort": "created", "direction": "asc"},
                    )
                    response.raise_for_status()
                    payload = response.json()
                except httpx.HTTPStatusError as exc:
                    return self._issue_http_failure(
                        exc.response,
                        flag="ok",
                        operation="Issue comment list",
                        fallback="list_failed",
                        denied_statuses=frozenset({401, 403, 404}),
                    )
                except (httpx.TransportError, httpx.TimeoutException) as exc:
                    return {
                        "ok": False,
                        "reasonCode": "outcome_unknown",
                        "summary": f"Issue comment list result unknown: {exc.__class__.__name__}.",
                    }
                if not isinstance(payload, list):
                    return {
                        "ok": False,
                        "reasonCode": "outcome_unknown",
                        "summary": "Issue comment list returned malformed evidence.",
                    }
                for comment in payload:
                    if not isinstance(comment, dict):
                        return {
                            "ok": False,
                            "reasonCode": "outcome_unknown",
                            "summary": "Issue comment list returned malformed evidence.",
                        }
                    comments.append(comment)
                if len(payload) < 100:
                    break
                if page == 5:
                    return {
                        "ok": False,
                        "reasonCode": "incomplete_evidence",
                        "summary": (
                            "Issue comment listing exhausted the bounded page budget with a full "
                            "final page; newer comments may remain unread."
                        ),
                    }
        return {"ok": True, "reasonCode": "listed", "summary": f"Listed {len(comments)} issue comments.", "comments": comments}

    async def create_issue_comment(
        self,
        *,
        repo: str,
        issue_number: int,
        body: str,
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Create one issue comment (one attempt's handoff creation)."""
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("create issue comments"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.post(
                    f"https://api.github.com/repos/{repo}/issues/{issue_number}/comments",
                    headers=headers,
                    json={"body": body},
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Issue comment create",
                    fallback="create_failed",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                # A lost response is an unknown result, not proof of failure:
                # the caller reconciles by the stable attempt marker.
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Issue comment create result unknown: {exc.__class__.__name__}.",
                }
            comment_id = payload.get("id") if isinstance(payload, dict) else None
            return {
                "ok": True,
                "reasonCode": "created",
                "summary": f"Created issue comment {comment_id}.",
                "commentId": comment_id,
                "comment": payload if isinstance(payload, dict) else {},
            }

    async def update_issue_comment(
        self,
        *,
        repo: str,
        comment_id: int,
        body: str,
        github_token: str | None = None,
    ) -> dict[str, Any]:
        """Update one issue comment (an attempt updates only its own comment)."""
        token, resolution_error = await self.resolve_github_token(
            github_token,
            repo=repo,
            operations=ISSUE_OPERATIONS,
        )
        if not token:
            return {
                "ok": False,
                "reasonCode": "auth_unavailable",
                "summary": resolution_error or self._missing_auth_summary("update issue comments"),
            }
        headers = self._github_headers(token)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.patch(
                    f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}",
                    headers=headers,
                    json={"body": body},
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                return self._issue_http_failure(
                    exc.response,
                    flag="ok",
                    operation="Issue comment update",
                    fallback="update_failed",
                    denied_statuses=frozenset({401, 403, 404}),
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return {
                    "ok": False,
                    "reasonCode": "outcome_unknown",
                    "summary": f"Issue comment update result unknown: {exc.__class__.__name__}.",
                }
            return {
                "ok": True,
                "reasonCode": "updated",
                "summary": f"Updated issue comment {comment_id}.",
                "commentId": comment_id,
                "comment": payload if isinstance(payload, dict) else {},
            }

__all__ = [
    "AutomatedReviewRequestResult",
    "CreatePRResult",
    "GitHubService",
    "ISSUE_OPERATIONS",
    "MergePRResult",
    "PullRequestReadinessResult",
    "PullRequestReconciliation",
]
