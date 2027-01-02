"""Bounded GitHub issue selection at the trusted issue-loading Activity boundary."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from markdown_it import MarkdownIt

from moonmind.workflows.adapters.github_service import ISSUE_OPERATIONS, GitHubService
from moonmind.workflows.temporal.github_issue_admission import (
    ENTRYPOINT_SEARCH,
    admit_for_entrypoint,
    recandidate_after_abandon,
)
from moonmind.workflows.temporal.github_issue_claim_lease import (
    UNREADABLE_RESERVATION_GRACE,
    parse_time,
)
from moonmind.workflows.temporal.github_issue_lifecycle import (
    ELIGIBLE_SETTLED_STATES,
    SETTLED_RECOVERY_NEEDED,
    STATUS_IN_PROGRESS,
    attempt_evidence_blocks_admission,
    interpret_issue,
)
from moonmind.workflows.temporal.github_issue_search_explanation import skip_category
from moonmind.workflows.temporal.issue_claim_store import ActiveIssueClaimConflict

# People, not automation, must finish an issue carrying this label: its
# remaining work needs Windows, special hardware, or another action no Linux
# container can perform. Selection skips it until a person removes the label.
GITHUB_MANUAL_ONLY_LABEL = "manual-only"

#: An explicit, declared dependency convention. "Blocked from starting" means
#: no useful implementation can begin; "blocked from completing" means the work
#: can proceed but final acceptance or closure waits. An issue whose body says
#: its *completion* depends on other issues can still receive the independently
#: useful work it also describes.
PREREQUISITE_SCOPE_START = "start"
PREREQUISITE_SCOPE_COMPLETION = "completion"

# Only a declaration whose own words name completion is completion-scoped.
# "Integration prerequisites", "Depends on", "Blocked by", and child lists keep
# their established start-blocking meaning until each is reviewed and migrated.
_COMPLETION_KEYWORDS = ("completion depends on",)

_PREREQUISITE_DECLARATION_RE = re.compile(
    r"(?P<keyword>\bCompletion depends on|\bIntegration prerequisites:|"
    r"(?:^|(?<=[.!?]))[ \t]*(?:[-*] )?(?:Depends on|Blocked by):?)\s*"
    r"(?P<refs>.+?)(?=\.(?:\s|$)|\n|$)",
    re.IGNORECASE | re.MULTILINE,
)

# A section whose heading names it as context rather than work. Parent links,
# sibling related-work sections, and superseded references stay contextual even
# when they are written as a checkbox list of issues.
_CONTEXT_SECTION_RE = re.compile(
    r"\b(related|superseded|see also|non-goals?|out of scope)\b", re.IGNORECASE
)

_CHECKBOX_PREFIX_RE = re.compile(r"^\[[ xX]\]\s+")

# GitHub renders a checkbox list item that leads with an issue reference as a
# tracked task, whatever heading sits above it. That rendering is the
# convention epics actually use, so the list itself declares the child instead
# of a heading phrase the parser would have to enumerate.
_LEADING_ISSUE_REFERENCE_RE = re.compile(r"^(?:[\w.-]+/[\w.-]+)?#[1-9]\d*")

_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+")

_ISSUE_LINK_RE = re.compile(
    r"\[[^\]\n]*\]\((https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*)\)"
)
_ISSUE_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")


def _normalize_issue_references(text: str) -> str:
    """Rewrite Markdown issue links and issue URLs to ``owner/repo#number``."""

    return _ISSUE_URL_RE.sub(r"\1#\2", _ISSUE_LINK_RE.sub(r"\1", text))


def _declares_tracked_child(entry: str) -> bool:
    """Whether a checkbox entry leads with an issue reference GitHub tracks."""

    return bool(
        _LEADING_ISSUE_REFERENCE_RE.match(_normalize_issue_references(entry).lstrip())
    )


def _declaration_scope(keyword: str) -> str:
    normalized = keyword.strip().lstrip("-* \t").casefold()
    return (
        PREREQUISITE_SCOPE_COMPLETION
        if normalized.startswith(_COMPLETION_KEYWORDS)
        else PREREQUISITE_SCOPE_START
    )


@dataclass
class PrerequisiteLookup:
    """Bound and reuse validated prerequisite reads within one admission scan."""

    states: dict[tuple[str, int], str] = field(default_factory=dict)
    epics: set[tuple[str, int]] = field(default_factory=set)
    pull_requests: set[tuple[str, int]] = field(default_factory=set)
    requests: int = 0
    completion_dependencies: list[dict[str, Any]] = field(default_factory=list)


def is_parent_epic(issue: Mapping[str, Any]) -> bool:
    """Whether the issue declares itself a parent epic through its labels."""

    labels = issue.get("labels")
    if not isinstance(labels, Sequence) or isinstance(labels, (str, bytes)):
        return False
    return any(
        str(label.get("name") if isinstance(label, Mapping) else label)
        .strip()
        .casefold()
        == "epic"
        for label in labels
    )


@dataclass(frozen=True)
class _DependencyDeclarations:
    scopes: dict[tuple[str, int], str]
    children: set[tuple[str, int]]
    prose_children: set[tuple[str, int]]


def _declared_dependencies(
    body: str, repository: str, *, parent_epic: bool = False
) -> _DependencyDeclarations:
    """Read declared dependencies and child lists, never contextual issue links.

    Each reference carries its declared scope. Only a declaration whose own
    words name completion (``Completion depends on``) is completion-scoped;
    everything else keeps its established start-blocking meaning, so no
    existing declaration is silently reinterpreted. Child lists and other
    conventions move deliberately, declaration by declaration.

    A ``parent_epic`` also declares a child with each top-level paragraph
    sentence that leads with an issue reference: epics assign remaining work
    to owning issues in prose as well as in tracking lists. Ordinary issues use
    the same shape to divide scope with siblings, so it stays contextual there.
    """
    declarations = [
        (match.group("refs"), _declaration_scope(match.group("keyword")), "dependency")
        for match in _PREREQUISITE_DECLARATION_RE.finditer(body)
    ]
    # Child lists declare dependencies even when a stale checkbox claims
    # completion. Their state is resolved by the same GitHub lookup as
    # sentence declarations, with one shared identity cache and request budget.
    child_section_level: int | None = None
    context_section_level: int | None = None
    tokens = MarkdownIt("commonmark").parse(body)
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0:
            level = int(token.tag[1:])
            heading = tokens[index + 1].content
            if child_section_level is not None and level <= child_section_level:
                child_section_level = None
            if context_section_level is not None and level <= context_section_level:
                context_section_level = None
            if child_section_level is None and heading.casefold() in {
                "child issues",
                "sub-issues",
            }:
                child_section_level = level
            elif context_section_level is None and _CONTEXT_SECTION_RE.search(heading):
                context_section_level = level
        elif (
            parent_epic
            and token.type == "inline"
            and index >= 1
            and tokens[index - 1].type == "paragraph_open"
            and tokens[index - 1].level == 0
            and context_section_level is None
        ):
            # Only each sentence's leading reference list is consumed below,
            # so later contextual mentions in the same sentence stay prose.
            declarations.extend(
                (sentence, PREREQUISITE_SCOPE_START, "prose")
                for sentence in _SENTENCE_BOUNDARY_RE.split(token.content)
                if _declares_tracked_child(sentence)
            )
        elif (
            token.type == "inline"
            and index >= 2
            and tokens[index - 1].type == "paragraph_open"
            and tokens[index - 2].type == "list_item_open"
        ):
            # Only the first paragraph of a rendered list item declares a
            # child. Markdown parsing excludes code and HTML-comment examples
            # while retaining legal heading indentation and nested sections.
            checkbox = _CHECKBOX_PREFIX_RE.match(token.content)
            entry = token.content[checkbox.end() :] if checkbox else token.content
            # An explicit child-issues section declares every entry it lists.
            # Elsewhere the GitHub tracking-list rendering is the declaration:
            # a checkbox entry leading with an issue reference. Headings that
            # name a section as context keep their references contextual.
            if child_section_level is not None or (
                checkbox is not None
                and context_section_level is None
                and _declares_tracked_child(entry)
            ):
                declarations.append((entry, PREREQUISITE_SCOPE_START, "child"))
    scopes: dict[tuple[str, int], str] = {}
    children: set[tuple[str, int]] = set()
    prose_children: set[tuple[str, int]] = set()
    dependencies: set[tuple[str, int]] = set()
    for declaration, scope, kind in declarations:
        text = _normalize_issue_references(declaration)
        if kind != "dependency":
            # A spaced dash introduces a title, including numeric titles such
            # as "2FA support". A spaced range must name its endpoint with #.
            text = re.split(r"\s+[-\u2013\u2014]\s+(?![\s#])", text, maxsplit=1)[0]
        # Consume only the leading reference list. Prose after the list can
        # contain parent, related, or other contextual issue references.
        text = re.sub(r"^issues?\s+", "", text, flags=re.IGNORECASE)
        while match := re.match(
            r"(?:([\w.-]+/[\w.-]+))?#([1-9]\d*)"
            r"(?:\s*[-\u2013\u2014]\s*#?([1-9]\d*))?",
            text,
        ):
            start = int(match.group(2))
            end = int(match.group(3) or start)
            if end < start or end - start >= 100:
                raise ValueError(
                    "GitHub prerequisite range is invalid or exceeds 100 issues."
                )
            for number in range(start, end + 1):
                key = (match.group(1) or repository, number)
                # A reference declared both ways keeps the stronger meaning:
                # nothing useful can start until it is resolved.
                if scopes.get(key) != PREREQUISITE_SCOPE_START:
                    scopes[key] = scope
                if kind == "child":
                    children.add(key)
                elif kind == "prose":
                    prose_children.add(key)
                else:
                    dependencies.add(key)
            text = text[match.end():].lstrip(" \t,;/")
            text = re.sub(r"^(?:and\b|&)\s*", "", text, flags=re.IGNORECASE)
    if len(scopes) > 100:
        raise ValueError("GitHub prerequisite declaration exceeds 100 issues.")
    return _DependencyDeclarations(
        scopes, children, prose_children - children - dependencies
    )


def _observed_prerequisite_state(payload: Mapping[str, Any]) -> str:
    github_state = str(payload["state"])
    if "pull_request" not in payload or github_state != "closed":
        return github_state
    merged_at = payload["pull_request"].get("merged_at")
    if isinstance(merged_at, str):
        try:
            if datetime.fromisoformat(merged_at).tzinfo is not None:
                return "merged"
        except ValueError:
            pass
    # Closing a PR without merging, or missing merge evidence, cannot satisfy it.
    return github_state


class PrerequisiteUnavailable(ValueError):
    """A prerequisite could not be read, so nothing is known about its state."""

    reason_code = "prerequisite_unavailable"


class _ExternalPrerequisiteUnavailable(PrerequisiteUnavailable):
    """Search can skip this candidate without changing repository authority."""

    def __init__(self, prerequisite: str, message: str):
        super().__init__(message)
        self.prerequisite = prerequisite


_PREREQUISITE_REQUEST_BUDGET = 100
_PREREQUISITE_RETRY_DELAY_SECONDS = 0.5
_PREREQUISITE_TRANSIENT_HTTP = {500, 502, 503, 504}


async def _read_prerequisite(
    client: httpx.AsyncClient,
    *,
    repository: str,
    number: int,
    headers: Mapping[str, str],
    lookup: PrerequisiteLookup,
) -> Any:
    attempts = 0
    while True:
        attempts += 1
        lookup.requests += 1
        try:
            response = await client.get(
                f"https://api.github.com/repos/{repository}/issues/{number}",
                headers=headers,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
                reason = f"HTTP {status}"
                transient = (
                    status in _PREREQUISITE_TRANSIENT_HTTP
                    and "Retry-After" not in exc.response.headers
                )
            else:
                reason = type(exc).__name__
                transient = isinstance(
                    exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
                )
            if (
                not transient
                or attempts >= 2
                or lookup.requests >= _PREREQUISITE_REQUEST_BUDGET
            ):
                # Do not include raw response bodies, URLs, or headers.
                suffix = "attempt" if attempts == 1 else "attempts"
                raise PrerequisiteUnavailable(
                    f"GitHub prerequisite lookup failed for {repository}#{number}: "
                    f"{reason} after {attempts} {suffix}."
                ) from exc
            await asyncio.sleep(_PREREQUISITE_RETRY_DELAY_SECONDS)


async def check_prerequisites(
    *,
    issue: Mapping[str, Any],
    repository: str,
    github_service: GitHubService,
    lookup: PrerequisiteLookup | None = None,
    include_completion: bool = False,
    admitted_workflow_id: str | None = None,
) -> list[dict[str, Any]]:
    """Resolve prerequisite state through authenticated GitHub reads only.

    An unresolved start-blocking prerequisite denies selection. Unresolved completion
    dependencies are recorded on ``lookup.completion_dependencies`` (when
    ``include_completion`` authorizes the extra reads) so the completion gate
    can hold closure without stopping independently useful implementation.
    """
    body = str(issue.get("body") or "")
    parent_epic = is_parent_epic(issue)
    declarations = _declared_dependencies(body, repository, parent_epic=parent_epic)
    scopes = declarations.scopes
    # An epic's prose naming another epic describes a peer program, not a
    # child; open peers that name each other would otherwise block both
    # forever. PR references in prose likewise describe implementation context,
    # not child issues. Tracked children stay issue-only; an explicit dependency
    # on a PR is satisfied by authenticated merge evidence, never closure alone.
    prose_children = declarations.prose_children
    refs = [
        (repo, number, scope)
        for (repo, number), scope in scopes.items()
        if include_completion or scope == PREREQUISITE_SCOPE_START
    ]
    refs.sort(key=lambda ref: ref[2] != PREREQUISITE_SCOPE_START)
    if not refs:
        return []
    lookup = lookup if lookup is not None else PrerequisiteLookup()
    # Keep credentials local to this read batch. Each repository needs its
    # own authorization, even when the references appear in the same issue.
    headers_by_repo: dict[str, dict[str, str]] = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for dependency_repo, number, scope in refs:
            key = (dependency_repo.casefold(), number)
            prerequisite_state = lookup.states.get(key)
            if prerequisite_state is None:
                if lookup.requests >= _PREREQUISITE_REQUEST_BUDGET:
                    raise ValueError(
                        "GitHub issue selection exceeded the 100-request prerequisite lookup budget; "
                        "select an explicit issue or narrow the issue search."
                    )
                headers = headers_by_repo.get(key[0])
                if not headers:
                    if admitted_workflow_id is not None:
                        headers, error = await github_service._operation_headers(
                            None, repo=dependency_repo,
                            admitted_workflow_id=admitted_workflow_id,
                            operation="read", action="read issue prerequisites",
                        )
                    else:
                        token, error = await github_service.resolve_github_token(
                            repo=dependency_repo, operations=ISSUE_OPERATIONS
                        )
                        headers = github_service._github_headers(token) if token else None
                    if not headers:
                        prerequisite = f"{dependency_repo}#{number}"
                        message = (
                            f"GitHub prerequisite lookup is unavailable for {prerequisite}: "
                            f"{error or 'No authorized GitHub credential.'}"
                        )
                        if key[0] != repository.casefold():
                            raise _ExternalPrerequisiteUnavailable(prerequisite, message)
                        raise PrerequisiteUnavailable(message)
                    headers_by_repo[key[0]] = headers
                payload = await _read_prerequisite(
                    client,
                    repository=dependency_repo,
                    number=number,
                    headers=headers,
                    lookup=lookup,
                )
                if (
                    not isinstance(payload, Mapping)
                    or payload.get("state") not in {"open", "closed"}
                    or payload.get("number") != number
                    or not _is_complete_open_reference(
                        {**payload, "state": "open"}, dependency_repo
                    )
                ):
                    raise ValueError(
                        "GitHub prerequisite identity or state is invalid."
                    )
                lookup.states[key] = _observed_prerequisite_state(payload)
                if "pull_request" in payload:
                    lookup.pull_requests.add(key)
                if is_parent_epic(payload):
                    lookup.epics.add(key)
                prerequisite_state = lookup.states[key]
            if key in lookup.pull_requests:
                if (dependency_repo, number) in prose_children:
                    continue
                if (dependency_repo, number) in declarations.children:
                    raise ValueError(
                        "GitHub prerequisite identity or state is invalid: "
                        f"{dependency_repo}#{number} is a pull request, not a child issue "
                        f"of {repository}#{issue.get('number')}."
                    )
                if prerequisite_state == "merged":
                    continue
            elif prerequisite_state != "open":
                continue
            if (dependency_repo, number) in prose_children and key in lookup.epics:
                continue
            if scope == PREREQUISITE_SCOPE_START:
                return [_prerequisite_blocker(dependency_repo, number)]
            dependency = _prerequisite_blocker(
                dependency_repo, number, scope=PREREQUISITE_SCOPE_COMPLETION
            )
            if dependency not in lookup.completion_dependencies:
                lookup.completion_dependencies.append(dependency)
    return []


def _prerequisite_blocker(
    repository: str, number: int, *, scope: str = PREREQUISITE_SCOPE_START
) -> dict[str, Any]:
    return {
        "source": "prerequisite",
        "repository": repository,
        "number": number,
        "scope": scope,
        "statusKnown": True,
        "done": False,
    }


def is_complete_open_issue(payload: Any, repository: str) -> bool:
    """Validate raw GitHub evidence before normalization can hide missing fields."""

    return (
        isinstance(payload, Mapping)
        and "pull_request" not in payload
        and _is_complete_open_reference(payload, repository)
    )


def _is_complete_open_reference(payload: Any, repository: str) -> bool:
    """Validate issue/PR identity before deciding whether epic prose owns it."""

    if not isinstance(payload, Mapping):
        return False
    number = payload.get("number")
    labels = payload.get("labels")
    route = "issues"
    if "pull_request" in payload:
        route = "pull"
        pull_request = payload["pull_request"]
        if (
            not isinstance(pull_request, Mapping)
            or str(pull_request.get("html_url")).casefold()
            != f"https://github.com/{repository}/pull/{number}".casefold()
        ):
            return False
    return (
        type(number) is int
        and number > 0
        and payload.get("state") == "open"
        and str(payload.get("html_url")).casefold()
        == f"https://github.com/{repository}/{route}/{number}".casefold()
        and isinstance(payload.get("title"), str)
        and bool(payload["title"].strip())
        and "body" in payload
        and isinstance(payload["body"], (str, type(None)))
        and isinstance(labels, list)
        and all(
            isinstance(label, Mapping)
            and isinstance(label.get("name"), str)
            and bool(label["name"].strip())
            for label in labels
        )
    )


_IN_PROGRESS_LABELS = frozenset(
    {
        STATUS_IN_PROGRESS,
        "status:in-progress",
        "status/in-progress",
        "status_in-progress",
        "status in-progress",
        "status: in progress",
        "status: inprogress",
        "in-progress",
        "in_progress",
        "in progress",
    }
)


def has_in_progress_status(issue: Mapping[str, Any]) -> bool:
    """Return True when the issue already carries an in-progress status label.

    Conservative retained-history input: exact canonical ``status: in-progress``
    and historical alias spellings all count as in-progress so old selectors
    never silently reselect them. New admission logic lives in
    :func:`is_lifecycle_selectable_candidate`.
    """
    labels = issue.get("labels")
    if not isinstance(labels, list):
        return False
    for label in labels:
        if isinstance(label, Mapping):
            name = label.get("name")
        else:
            name = label
        if not isinstance(name, str):
            continue
        if name.strip().lower() in _IN_PROGRESS_LABELS:
            return True
    return False


def is_lifecycle_selectable_candidate(
    issue: Mapping[str, Any],
    attempt_context: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when the shared lifecycle policy admits the candidate.

    Only Available (fresh) and Recovery-needed (continuation) settled states
    are selectable, and supplied unresolved active-attempt evidence always
    blocks admission even when the in-progress label is missing.
    """
    labels = issue.get("labels")
    if isinstance(labels, list):
        names: list[Any] = []
        for label in labels:
            names.append(label.get("name") if isinstance(label, Mapping) else label)
    else:
        names = []
    interpretation = interpret_issue(
        {"state": issue.get("state", "open"), "labels": names}
    )
    if interpretation.settled not in ELIGIBLE_SETTLED_STATES:
        return False
    if attempt_evidence_blocks_admission(attempt_context):
        return False
    return True


def _recovery_handoff_usable(handoff: Mapping[str, Any] | None) -> bool:
    """Return True when supplied handoff evidence can drive a continuation."""
    if not isinstance(handoff, Mapping):
        return False

    def _truthy(value: Any) -> bool:
        if value is True:
            return True
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, Mapping):
            return bool(value)
        return False

    stopped = handoff.get("predecessor_stopped", handoff.get("predecessorStopped"))
    usable = handoff.get("handoff_usable", handoff.get("handoffUsable"))
    return _truthy(stopped) and _truthy(usable)


_AUTHOR_QUALIFIER_RE = re.compile(
    r"(?P<neg>[-+])?\bauthor\s*:\s*(?P<value>\"[^\"]*\"|'[^']*'|[^\s()]+)",
    re.IGNORECASE,
)


def _is_inside_quotes(text: str, pos: int) -> bool:
    """Return True when *pos* sits inside a single/double-quoted literal."""
    in_single = False
    in_double = False
    for ch in text[:pos]:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
    return in_single or in_double


def _strip_author_qualifiers(query: str) -> tuple[str, list[dict[str, Any]]]:
    """Remove backend-recognized author qualifiers outside quoted literals."""
    found: list[dict[str, Any]] = []

    def _replace(match: re.Match[str]) -> str:
        if _is_inside_quotes(query, match.start()):
            return match.group(0)
        found.append(
            {
                "raw": match.group(0),
                "negated": bool(match.group("neg")) and match.group("neg") == "-",
                "value": match.group("value"),
            }
        )
        return " "

    cleaned = _AUTHOR_QUALIFIER_RE.sub(_replace, query)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned, found


def _normalize_author_value(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


def _validated_author_scope(
    *,
    query: str,
    authenticated_login: str,
) -> tuple[str, dict[str, Any] | None]:
    """Apply the self-only author constraint or return a field error.

    Returns ``(effective_query, error)`` where error carries ``reasonCode``
    ``conflicting_author_filter`` and ``field`` ``issueSearch`` when the
    user's own author qualifiers conflict with the required scope.
    """
    cleaned, qualifiers = _strip_author_qualifiers(query)
    if not qualifiers:
        return f"({query.strip()}) author:{authenticated_login}" if query.strip() else f"author:{authenticated_login}", None
    for qualifier in qualifiers:
        raw_value = _normalize_author_value(str(qualifier["value"]))
        if not raw_value:
            return "", {
                "reasonCode": "conflicting_author_filter",
                "field": "issueSearch",
                "error": (
                    "Unsupported author qualifier in the GitHub issue search field. "
                    'Remove the author: filter or explicitly enable "Include issues '
                    'created by other users" to search other accounts.'
                ),
            }
        negated = bool(qualifier["negated"])
        is_self = raw_value.casefold() in {"@me"} or raw_value.casefold() == authenticated_login.casefold()
        if negated or not is_self:
            return "", {
                "reasonCode": "conflicting_author_filter",
                "field": "issueSearch",
                "error": (
                    "The GitHub issue search field contains an author filter for another "
                    'account. Remove it or explicitly enable "Include issues created by '
                    'other users" to search other accounts.'
                ),
            }
    # All qualifiers reference the same authenticated account: normalize to a
    # single constraint without duplicates.
    if cleaned:
        return f"({cleaned}) author:{authenticated_login}", None
    return f"author:{authenticated_login}", None


def _selected_author_identity(candidate: Mapping[str, Any]) -> dict[str, Any] | None:
    user = candidate.get("user")
    if not isinstance(user, Mapping):
        return None
    user_id = user.get("id")
    login = user.get("login")
    if type(user_id) is not int or user_id <= 0:
        return None
    if not isinstance(login, str) or not login.strip():
        return None
    return {"id": user_id, "login": login.strip()}


def _sample_rank(reason: str) -> int:
    """Owner evidence outranks retry evidence, which outranks bare reasons."""
    if reason in CLAIM_EVIDENCE_EXCLUSIONS:
        return 2
    if reason in RETRY_EVIDENCE_EXCLUSIONS:
        return 1
    return 0


def _record_rejection(
    counts: dict[str, Any], issue_number: int, reason: str, **details: Any
) -> None:
    """Retain bounded diagnostic samples without changing admission authority."""
    reasons = counts.setdefault("rejectionCounts", {})
    reasons[reason] = reasons.get(reason, 0) + 1
    # Every skip, for the verdict only: the tool drops it before saving evidence.
    counts.setdefault("skippedIssues", {})[issue_number] = (
        skip_category(reason, details.get("lifecycleState")),
        details.get("prerequisite"),
    )
    if reason == "cooling_down":
        claim = details.get("claimEvidence") or {}
        retry = claim.get("retry") or {}
        deadline = parse_time(retry.get("cooldownUntil") or claim.get("cooldownUntil"))
        if deadline is not None:
            # Track the earliest deadline even if the rejection sample is full.
            next_retry = counts.get("nextRetryWindow") or {}
            previous = parse_time(next_retry.get("retryAt"))
            if previous is None or deadline < previous:
                counts["nextRetryWindow"] = {
                    "issueNumber": issue_number,
                    "retryAt": deadline.isoformat(),
                }
    samples = counts.setdefault("rejectedCandidates", [])
    # Keep owner and retry diagnostics visible behind a full page of label rejects.
    if len(samples) >= 20:
        rank = _sample_rank(reason)
        for index, sample in enumerate(samples):
            if _sample_rank(sample["reasonCode"]) < rank:
                samples.pop(index)
                break
    if len(samples) < 20:
        samples.append({"issueNumber": issue_number, "reasonCode": reason, **details})
    counts["rejectedCandidatesTruncated"] = sum(reasons.values()) > len(samples)


def _record_blocked(
    counts: dict[str, Any], issue_number: int, blockers: Sequence[Mapping[str, Any]]
) -> None:
    """Record what blocks a candidate without copying any issue text.

    Admission treats every blocker alike. The operator cannot: a hold needs a
    person, while a prerequisite needs the other issue to finish.
    """
    blocker = blockers[0]
    if any(item.get("label") == GITHUB_MANUAL_ONLY_LABEL for item in blockers):
        _record_rejection(counts, issue_number, "manual_hold")
    elif prerequisite := blocker.get("unavailablePrerequisite"):
        _record_rejection(
            counts, issue_number, "github_evidence_unavailable", prerequisite=prerequisite
        )
    elif blocker.get("source") in {"label", "body"}:
        _record_rejection(counts, issue_number, "declared_blocker")
    elif blocker.get("repository") and blocker.get("number"):
        _record_rejection(
            counts,
            issue_number,
            "blocked_prerequisite",
            prerequisite=f"{blocker['repository']}#{blocker['number']}",
        )
    else:
        _record_rejection(counts, issue_number, "blocked_prerequisite")


#: Actionable distinctions for a candidate that still carries an advisory
#: in-progress label after reassessment. Diagnostics only; never GitHub labels.
_RESERVATION_EXCLUSION_REASONS = {
    "live_or_legacy_owner": "live_or_legacy_reservation",
    "successor_observed": "live_reservation",
    "claim_changed": "reservation_changed",
    "settled_status_retained": "lifecycle_ineligible",
    "operator_hold": "operator_hold",
    "claim_read_failure": "github_evidence_unavailable",
    "publication_review_pending": "publication_review_pending",
    "claim_actor_unavailable": "github_evidence_unavailable",
    "untrusted_claim_poster": "untrusted_claim_evidence",
    # The comments were read; one just cannot be parsed, so it still reserves.
    "claim_evidence_incomplete": "claim_evidence_incomplete",
    "conflicting_attempt_copies": "conflicting_attempt_copies",
}


def reservation_exclusion_reason(reconciliation: Mapping[str, Any] | None) -> str:
    """Report why an advisory status label survived reassessment."""
    if not reconciliation:
        return "stale_status_label_unreconciled"
    return _RESERVATION_EXCLUSION_REASONS.get(
        str(reconciliation.get("reasonCode") or ""), "live_or_legacy_reservation"
    )


#: Exclusions backed by a specific attempt record, which therefore name an
#: owner worth keeping in the bounded diagnostic sample.
CLAIM_EVIDENCE_EXCLUSIONS = frozenset(
    {
        "active_attempt_conflict",
        "live_reservation",
        "unleased_reservation",
        "operator_hold",
        "conflicting_attempt_copies",
    }
)

#: Exclusions derived from an issue's portable retry history, whose samples
#: carry the allowance and the charged attempts.
RETRY_EVIDENCE_EXCLUSIONS = frozenset({"budget_exhausted", "cooling_down"})

#: Exclusions that mean "someone else is reserving this issue right now",
#: as opposed to lifecycle, author, or prerequisite exclusions.
RESERVATION_EXCLUSIONS = frozenset(
    {
        "active_attempt_conflict",
        "live_reservation",
        "live_or_legacy_reservation",
        "unleased_reservation",
        "operator_hold",
        "reservation_changed",
        "stale_status_label_unreconciled",
    }
)

#: Plain-language causes as ``(singular, plural)`` phrases. Unlisted reason
#: codes fall back to their own words.
_EXCLUSION_PHRASES = {
    "budget_exhausted": ("historical attempt limits", "historical attempt limits"),
    "lifecycle_ineligible": ("lifecycle status", "lifecycle status"),
    "blocked_prerequisite": ("a prerequisite", "prerequisites"),
    "manual_hold": ("a manual hold", "manual holds"),
    "declared_blocker": ("a declared blocker", "declared blockers"),
    "github_evidence_unavailable": (
        "GitHub evidence that could not be read",
        "GitHub evidence that could not be read",
    ),
    "cooling_down": ("cooldown", "cooldown"),
    "author_mismatch": ("author scope", "author scope"),
    "recovery_handoff_missing": ("a missing recovery handoff", "missing recovery handoffs"),
    "publication_review_pending": ("an accepted PR awaiting status recovery", "accepted PRs awaiting status recovery"),
}


def _exclusion_breakdown(counts: Mapping[str, Any]) -> str:
    """One sentence: how many candidates each cause blocked, largest first."""
    reasons = counts.get("rejectionCounts", {})
    unfinished = int(counts.get("unfinishedAttemptAccounting") or 0)
    parts = []
    for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0])):
        singular, plural = _EXCLUSION_PHRASES.get(
            reason, (reason.replace("_", " "), reason.replace("_", " "))
        )
        phrase = singular if count == 1 else plural
        if reason == "budget_exhausted" and unfinished:
            phrase += f" ({unfinished} with attempts that never recorded an outcome)"
        if not parts:
            verb = "issue was" if count == 1 else "issues were"
            parts.append(f"{count} matching {verb} blocked by {phrase}")
        else:
            parts.append(f"{count} by {phrase}")
    if len(parts) > 2:
        return ", ".join(parts[:-1]) + ", and " + parts[-1] + "."
    return " and ".join(parts) + "."


def _exclusion_summary(counts: Mapping[str, Any]) -> str:
    reasons = counts.get("rejectionCounts", {})
    if not reasons:
        return ""
    summary = " " + _exclusion_breakdown(counts)
    next_retry = counts.get("nextRetryWindow")
    if next_retry:
        deadline = parse_time(next_retry["retryAt"])
        summary += (
            f" Next retry window: #{next_retry['issueNumber']} at "
            f"{deadline:%Y-%m-%d %H:%M:%S} UTC."
        )
    if reasons.get("budget_exhausted"):
        summary += (
            " Historical attempt limits charge each issue's recorded attempts "
            "against its retry allowance; searchEvidence.rejectedCandidates lists "
            "the charged attempts. Removing status labels or including other "
            "authors does not change them. An attempt that never recorded an "
            "outcome is finished by its owning deployment's claim sweep, or an "
            "operator can record an audited retry reset "
            "(tools/reset_issue_retry_allowance.py)."
        )
    conflicts = sum(reasons.get(reason, 0) for reason in RESERVATION_EXCLUSIONS)
    if conflicts:
        grace_minutes = int(UNREADABLE_RESERVATION_GRACE.total_seconds() // 60)
        samples = counts.get("rejectedCandidates", [])
        examples = [
            f"#{item['issueNumber']}"
            for item in samples
            if item["reasonCode"] in CLAIM_EVIDENCE_EXCLUSIONS
        ] or [
            f"#{item['issueNumber']}"
            for item in samples
            if item["reasonCode"] in RESERVATION_EXCLUSIONS
        ]
        examples = examples[:5]
        summary += f" {conflicts} candidate(s) are reserved by another attempt"
        if examples:
            summary += " (" + ", ".join(examples) + ")"
        summary += (
            ". Inspect searchEvidence.rejectedCandidates for the recorded owner "
            "and reservation status. A live reservation expires on its own, and a "
            f"version-1 reservation without a lease stops reserving {grace_minutes} "
            "minutes after GitHub recorded it; removing a status label changes "
            "neither."
        )
    return summary


async def resolve_issue(
    *,
    repository: str,
    query: str,
    github_service: GitHubService,
    blockers_from_issue: Callable[[Mapping[str, Any]], Awaitable[list[dict[str, Any]]]],
    reconcile_candidate: Callable[[int], Awaitable[Mapping[str, Any]]] | None = None,
    attempt_evidence_resolver: Callable[
        [Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]
    ]
    | None = None,
    recovery_handoff: Mapping[str, Any] | None = None,
    resolve_recovery_candidate: Callable[[int], Awaitable[Mapping[str, Any] | None]] | None = None,
    attempt_context: Mapping[str, Any] | None = None,
    pr_identities: Sequence[Mapping[str, Any]] | None = None,
    retry_policy: Mapping[str, Any] | None = None,
    reads_complete: Mapping[str, Any] | None = None,
    active_attempt_comments: Sequence[Mapping[str, Any]] | None = None,
    own_announcement_abandoned: bool | None = None,
    writers_settled: bool | None = None,
    reserve_candidate: Callable[[int], Awaitable[bool]] | None = None,
    include_all_authors: bool = False,
    newest_first: bool = False,
    project_source: Mapping[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
) -> tuple[int | None, dict[str, Any]]:
    """Select the first eligible open issue by creation date within 500 rows.

    Candidates are scanned oldest first unless ``newest_first`` is set, for
    queries and blank searches alike; a project source keeps its own order.

    The default selector admits only Available and Recovery-needed lifecycle
    states and skips issues already marked with an in-progress status label so
    concurrent work is not selected twice. Supplied unresolved active-attempt
    evidence blocks admission even when the label is missing.

    A Recovery-needed candidate additionally requires usable handoff evidence
    (``predecessor_stopped`` plus ``handoff_usable``): without it the later
    start transition denies the continuation deterministically, so the scan
    passes the candidate over instead of returning it.

    Every surviving candidate additionally passes the one shared exact-issue
    admission boundary used by explicit/orchestration/continuation paths
    (issue #4178) with its pinned repository/issue identity. Per-candidate
    attempt evidence comes from ``attempt_evidence_resolver`` when supplied,
    otherwise from the caller-supplied ``attempt_context``; the remaining
    Req-1 bundle entries (blockers on the fallback-scan path, PR identities,
    retry policy, read completeness, validated attempt comments) are threaded
    through when the caller supplies them. Incomplete pagination or failed
    reads remain unknown evidence upstream of this function and never an
    empty owner set.

    ``evidence`` is filled in place, so a caller still has the decisions made
    before a raised read failure ended the scan.
    """

    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError(
            "GitHub issue search requires an explicit owner/repository scope."
        )
    if type(include_all_authors) is not bool:
        raise ValueError(
            "GitHub issue search requires include_all_authors to be a boolean."
        )
    if not isinstance(newest_first, bool):
        raise ValueError("GitHub issue search requires newest_first to be a boolean.")
    direction = "desc" if newest_first else "asc"
    normalized_query = query if isinstance(query, str) else ""
    is_blank_search = not normalized_query.strip()
    # Req 4 recandidate gate (issue #4178): a search may consider another
    # candidate only after its own abandoned announcement and writers are
    # conclusively settled. Ordinary first selections pass no signals and
    # proceed; a present-but-unsettled recandidate context blocks selection
    # rather than silently scanning on.
    if own_announcement_abandoned is not None or writers_settled is not None:
        gate = recandidate_after_abandon(
            own_announcement_abandoned=bool(own_announcement_abandoned),
            writers_settled=bool(writers_settled),
        )
        if not gate["allowed"]:
            return None, {
                "searchEvidence": {
                    "authorScope": "all" if include_all_authors else "authenticated_user",
                    "fallbackScanning": is_blank_search,
                    "pagesExamined": 0,
                    "candidatesExamined": 0,
                    "authorMismatchesSkipped": 0,
                },
                "error": gate["summary"],
            }
    evidence = evidence if evidence is not None else {}
    counts = evidence["searchEvidence"] = {
        "authorScope": "all" if include_all_authors else "authenticated_user",
        "fallbackScanning": is_blank_search,
        "pagesExamined": 0,
        "candidatesExamined": 0,
        "authorMismatchesSkipped": 0,
    }

    async def candidate_blockers_for(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            return await blockers_from_issue(issue)
        except _ExternalPrerequisiteUnavailable as exc:
            return [{"unavailablePrerequisite": exc.prerequisite}]

    if not project_source:
        counts["issueOrder"] = "newest_first" if newest_first else "oldest_first"
    project_queue = None
    if project_source:
        from moonmind.workflows.temporal.github_project import ProjectError, discover_project_queue

        if not is_blank_search:
            return None, {**evidence, "reasonCode": "conflicting_project_search", "error": "Use project columns and view filters instead of combining a project with issue search."}
        try:
            project_queue = await discover_project_queue(github_service, repository, project_source)
        except ProjectError as exc:
            return None, {**evidence, "reasonCode": exc.code, "error": str(exc)}
        counts["project"] = project_queue.evidence
    token, error = await github_service.resolve_github_token(
        repo=repository, operations=ISSUE_OPERATIONS
    )
    if not token:
        return None, {
            **evidence,
            "error": error or "GitHub issue search is unavailable.",
            "reasonCode": "search_credential_unavailable",
        }

    authenticated_user: dict[str, Any] | None = None
    effective_query = normalized_query
    if not include_all_authors:
        authenticated_user, identity_failure = await github_service.get_authenticated_user(
            token=token
        )
        if authenticated_user is None:
            failure = identity_failure or {}
            return None, {
                **evidence,
                "error": str(
                    failure.get("summary")
                    or "MoonMind could not determine the GitHub account used for this search."
                ),
                "reasonCode": str(failure.get("reasonCode") or "identity_unavailable"),
                **(
                    {"httpStatus": failure["httpStatus"]}
                    if failure.get("httpStatus") is not None
                    else {}
                ),
            }
        counts["authenticatedUser"] = dict(authenticated_user)
        if not is_blank_search:
            effective_query, scope_error = _validated_author_scope(
                query=normalized_query,
                authenticated_login=str(authenticated_user["login"]),
            )
            if scope_error is not None:
                return None, {
                    **evidence,
                    **scope_error,
                }

    async with httpx.AsyncClient(timeout=30.0) as client:
        for page in range(1, 6):
            if project_queue is not None:
                payload = project_queue.items[(page - 1) * 100:page * 100]
            elif not is_blank_search:
                url = "https://api.github.com/search/issues"
                if include_all_authors:
                    scoped_q = f"{normalized_query} repo:{repository} is:issue is:open"
                else:
                    scoped_q = (
                        f"{effective_query} repo:{repository} is:issue is:open"
                    )
                params = {
                    "q": scoped_q,
                    "sort": "created",
                    "order": direction,
                    "per_page": 100,
                    "page": page,
                }
            else:
                url = f"https://api.github.com/repos/{repository}/issues"
                params = {
                    "state": "open",
                    "sort": "created",
                    "direction": direction,
                    "per_page": 100,
                    "page": page,
                }
                if not include_all_authors and authenticated_user is not None:
                    params["creator"] = str(authenticated_user["login"])
            try:
                if project_queue is not None:
                    response = None
                else:
                    response = await client.get(
                        url, params=params, headers=github_service._github_headers(token)
                    )
                    response.raise_for_status()
                    payload = response.json()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in {401, 403}:
                    return None, {
                        **evidence,
                        "error": (
                            "GitHub issue search is not authorized for this repository."
                        ),
                        "reasonCode": "search_auth_failure",
                        "httpStatus": status,
                    }
                if status == 429:
                    return None, {
                        **evidence,
                        "error": "GitHub rate limit reached during issue search.",
                        "reasonCode": "provider_rate_limited",
                        "httpStatus": status,
                    }
                if status >= 500:
                    return None, {
                        **evidence,
                        "error": "GitHub is unavailable during issue search.",
                        "reasonCode": "provider_unavailable",
                        "httpStatus": status,
                    }
                return None, {
                    **evidence,
                    "error": f"GitHub issue search failed: {type(exc).__name__}.",
                    "reasonCode": "provider_unavailable",
                }
            except (httpx.HTTPError, ValueError) as exc:
                return None, {
                    **evidence,
                    "error": f"GitHub issue search failed: {type(exc).__name__}.",
                    "reasonCode": "provider_unavailable",
                }
            counts["pagesExamined"] += 1
            if not is_blank_search and (
                not isinstance(payload, Mapping)
                or payload.get("incomplete_results") is not False
            ):
                return None, {
                    **evidence,
                    "error": "GitHub returned incomplete or malformed search evidence.",
                    "reasonCode": "incomplete_evidence",
                }
            candidates = payload.get("items") if not is_blank_search else payload
            if not isinstance(candidates, list) or len(candidates) > 100:
                return None, {
                    **evidence,
                    "error": "GitHub returned malformed issue candidates.",
                    "reasonCode": "incomplete_evidence",
                }
            for candidate in candidates:
                counts["candidatesExamined"] += 1
                if project_queue is not None:
                    number = candidate["content"]["number"]
                    try:
                        response = await client.get(
                            f"https://api.github.com/repos/{repository}/issues/{number}",
                            headers=github_service._github_headers(token),
                        )
                        response.raise_for_status()
                        candidate = response.json()
                    except (httpx.HTTPError, ValueError):
                        return None, {**evidence, "reasonCode": "project_read_incomplete", "error": "Project issue detail could not be read."}
                    if not isinstance(candidate, dict) or candidate.get("number") != number:
                        return None, {**evidence, "reasonCode": "project_read_incomplete", "error": "Project issue detail does not match its selected identity."}
                    if candidate.get("state") == "closed":
                        _record_rejection(counts, number, "candidate_closed")
                        continue
                    if not project_queue.matches(candidate, project_queue.bindings[number]):
                        _record_rejection(counts, number, "project_view_filter")
                        continue
                if not isinstance(candidate, Mapping):
                    return None, {
                        **evidence,
                        "error": "GitHub returned a malformed issue candidate.",
                        "reasonCode": "incomplete_evidence",
                    }
                if "pull_request" in candidate:
                    counts["pullRequestsSkipped"] = (
                        counts.get("pullRequestsSkipped", 0) + 1
                    )
                    continue
                if not is_complete_open_issue(candidate, repository):
                    return None, {
                        **evidence,
                        "error": "GitHub candidate identity, state, or blocker evidence is invalid.",
                        "reasonCode": "invalid_author_evidence"
                        if authenticated_user is not None
                        and not isinstance(candidate.get("user"), Mapping)
                        else "incomplete_evidence",
                    }
                # Self-only author validation happens before expensive
                # dependency/attempt checks and before any announcement or
                # mutation. Compare durable account IDs: a matching login with
                # a different ID does not qualify, while a matching ID with an
                # updated login is the same account.
                if authenticated_user is not None:
                    selected_author = _selected_author_identity(candidate)
                    if selected_author is None:
                        return None, {
                            **evidence,
                            "error": (
                                "GitHub returned an issue candidate without verifiable "
                                "author identity."
                            ),
                            "reasonCode": "invalid_author_evidence",
                        }
                    if selected_author["id"] != authenticated_user["id"]:
                        counts["authorMismatchesSkipped"] = (
                            int(counts.get("authorMismatchesSkipped") or 0) + 1
                        )
                        _record_rejection(
                            counts, candidate["number"], "author_mismatch"
                        )
                        continue
                normalized = dict(candidate)
                labels = candidate["labels"]
                normalized["labels"] = [label["name"] for label in labels]
                # A status label is advisory bookkeeping, never ownership. An
                # in-progress candidate is reassessed against current attempt
                # evidence; only a live reservation, an explicit hold, or
                # unreadable evidence still excludes it.
                reconciliation: Mapping[str, Any] | None = None
                advisory_only = has_in_progress_status(
                    normalized
                ) and is_lifecycle_selectable_candidate(
                    {
                        **normalized,
                        "labels": [
                            label
                            for label in normalized["labels"]
                            if str(label).strip().lower() not in _IN_PROGRESS_LABELS
                        ],
                    }
                )
                if advisory_only and reconcile_candidate is not None:
                    reconciliation = await reconcile_candidate(candidate["number"])
                    if reconciliation.get("reclaimed"):
                        normalized["labels"] = [
                            label
                            for label in normalized["labels"]
                            if str(label).strip().lower() not in _IN_PROGRESS_LABELS
                        ]
                if advisory_only and has_in_progress_status(normalized):
                    _record_rejection(
                        counts,
                        candidate["number"],
                        reservation_exclusion_reason(reconciliation),
                        reservationEvidence=dict(reconciliation or {}) or None,
                    )
                    continue
                if not is_lifecycle_selectable_candidate(normalized):
                    _record_rejection(
                        counts,
                        candidate["number"],
                        "lifecycle_ineligible",
                        lifecycleState=interpret_issue(normalized).settled,
                    )
                    continue
                candidate_recovery = recovery_handoff
                if interpret_issue(normalized).settled == SETTLED_RECOVERY_NEEDED and resolve_recovery_candidate:
                    candidate_recovery = await resolve_recovery_candidate(candidate["number"]) or recovery_handoff
                if interpret_issue(
                    {"state": "open", "labels": normalized["labels"]}
                ).settled == SETTLED_RECOVERY_NEEDED and not _recovery_handoff_usable(
                    candidate_recovery
                ):
                    _record_rejection(
                        counts, candidate["number"], "recovery_handoff_missing"
                    )
                    continue
                if attempt_evidence_resolver is not None:
                    candidate_attempt_context: (
                        Mapping[str, Any] | None
                    ) = await attempt_evidence_resolver(normalized)
                    if attempt_evidence_blocks_admission(candidate_attempt_context):
                        _record_rejection(
                            counts, candidate["number"], "active_attempt_conflict"
                        )
                        continue
                else:
                    candidate_attempt_context = attempt_context
                # Same shared exact-issue admission boundary as explicit /
                # orchestration / continuation paths (issue #4178): the
                # search entrypoint admits with its pinned identity plus the
                # full Req-1 bundle. Trusted blocker evidence is resolved per
                # candidate and threaded into the admit decision itself (not a
                # post-hoc skip): a blocked candidate is denied as
                # blocked_prerequisite on both the query and fallback paths.
                candidate_blockers: (
                    list[dict[str, Any]] | None
                ) = await candidate_blockers_for(normalized)
                shared = admit_for_entrypoint(
                    ENTRYPOINT_SEARCH,
                    repository=repository,
                    issue_number=int(candidate["number"]),
                    issue={"state": "open", "labels": normalized["labels"]},
                    attempt_context=candidate_attempt_context,
                    blockers=candidate_blockers,
                    pr_identities=pr_identities,
                    retry_policy=retry_policy,
                    reads_complete=reads_complete,
                    active_attempt_comments=active_attempt_comments,
                )
                if not shared.allowed:
                    if shared.reason_code == "read_failure":
                        return None, {
                            **evidence,
                            "error": shared.summary,
                            "reasonCode": "read_failure",
                        }
                    if shared.reason_code == "blocked_prerequisite":
                        _record_blocked(counts, candidate["number"], candidate_blockers)
                    else:
                        _record_rejection(
                            counts, candidate["number"], shared.reason_code
                        )
                    continue
                if candidate_blockers:
                    _record_blocked(counts, candidate["number"], candidate_blockers)
                    continue
                # Confirm current identity/lifecycle inside the bounded scan so
                # a stale first candidate does not fail the whole scheduled tick.
                try:
                    current_response = await client.get(
                        f"https://api.github.com/repos/{repository}/issues/{candidate['number']}",
                        headers=github_service._github_headers(token),
                    )
                    current_response.raise_for_status()
                    current = current_response.json()
                except (httpx.HTTPError, ValueError) as exc:
                    return None, {
                        **evidence,
                        "error": f"Candidate confirmation failed: {type(exc).__name__}.",
                        "reasonCode": "provider_unavailable",
                    }
                if (
                    not isinstance(current, Mapping)
                    or current.get("number") != candidate["number"]
                ):
                    return None, {
                        **evidence,
                        "error": "Candidate confirmation returned a different or malformed issue.",
                        "reasonCode": "incomplete_evidence",
                    }
                if current.get("state") == "closed":
                    _record_rejection(counts, candidate["number"], "candidate_closed")
                    continue
                if not is_complete_open_issue(current, repository):
                    return None, {
                        **evidence,
                        "error": "Candidate confirmation evidence is incomplete.",
                        "reasonCode": "incomplete_evidence",
                    }
                if not is_lifecycle_selectable_candidate(current):
                    _record_rejection(
                        counts,
                        candidate["number"],
                        "lifecycle_ineligible",
                        lifecycleState=interpret_issue(current).settled,
                    )
                    continue
                if current_blockers := await candidate_blockers_for(current):
                    _record_blocked(counts, candidate["number"], current_blockers)
                    continue
                if interpret_issue(current).settled == SETTLED_RECOVERY_NEEDED and resolve_recovery_candidate:
                    candidate_recovery = await resolve_recovery_candidate(candidate["number"]) or recovery_handoff
                if interpret_issue(
                    current
                ).settled == SETTLED_RECOVERY_NEEDED and not _recovery_handoff_usable(
                    candidate_recovery
                ):
                    _record_rejection(
                        counts, candidate["number"], "recovery_handoff_missing"
                    )
                    continue
                # Recheck author scope on the authoritative issue read before
                # granting a durable claim; a search hit alone is not authority.
                selected_author = _selected_author_identity(current)
                if authenticated_user is not None:
                    if selected_author is None:
                        return None, {
                            **evidence,
                            "error": "Candidate confirmation author evidence is incomplete.",
                            "reasonCode": "invalid_author_evidence",
                        }
                    if selected_author["id"] != authenticated_user["id"]:
                        counts["authorMismatchesSkipped"] += 1
                        _record_rejection(
                            counts, candidate["number"], "author_mismatch"
                        )
                        continue
                try:
                    if project_queue is not None:
                        from moonmind.workflows.temporal.github_project import ProjectClient, ProjectError

                        binding = project_queue.bindings[int(candidate["number"])]
                        if not project_queue.matches(current, binding):
                            _record_rejection(counts, candidate["number"], "project_view_filter")
                            continue
                        try:
                            observed = await ProjectClient(github_service, repository).read_item(binding)
                        except ProjectError as exc:
                            return None, {**evidence, "reasonCode": exc.code, "error": str(exc)}
                        if observed["optionId"] != binding["sourceOptionId"]:
                            _record_rejection(counts, candidate["number"], "project_column_changed")
                            continue
                    if reserve_candidate is not None and not await reserve_candidate(
                        int(candidate["number"])
                    ):
                        _record_rejection(
                            counts, candidate["number"], "reservation_rejected"
                        )
                        continue
                except ActiveIssueClaimConflict as exc:
                    reason = exc.evidence.get("reasonCode") or "active_attempt_conflict"
                    _record_rejection(
                        counts,
                        candidate["number"],
                        reason,
                        claimEvidence=exc.evidence,
                    )
                    retry = exc.evidence.get("retry")
                    if (
                        reason == "budget_exhausted"
                        and isinstance(retry, Mapping)
                        and retry.get("unresolvedAttempts")
                    ):
                        counts["unfinishedAttemptAccounting"] = (
                            int(counts.get("unfinishedAttemptAccounting") or 0) + 1
                        )
                    continue
                if selected_author is not None:
                    counts["selectedIssueAuthor"] = dict(selected_author)
                evidence["selectedIssue"] = dict(current)
                if project_queue is not None:
                    evidence["selectedProjectItem"] = dict(project_queue.bindings[candidate["number"]])
                    counts["project"]["selectedColumn"] = project_queue.bindings[candidate["number"]]["sourceColumn"]
                return candidate["number"], evidence
            if (project_queue is not None and page * 100 >= len(project_queue.items)) or (project_queue is None and len(candidates) < 100):
                # An idle search is a completed search that selected nothing;
                # lead with that and the operational causes, not author scope.
                idle = "Search completed without selecting an issue."
                if project_queue is not None:
                    skipped = project_queue.evidence["skipped"]
                    idle = "Project scan completed without selecting an issue."
                    if skipped:
                        idle += " Excluded project items: " + ", ".join(f"{reason}={count}" for reason, count in sorted(skipped.items())) + "."
                if unread := counts.get("rejectionCounts", {}).get(
                    "github_evidence_unavailable"
                ):
                    # An unread candidate may have been ready, so this is an
                    # unfinished lookup rather than a search that found nothing.
                    return None, {
                        **evidence,
                        "error": (
                            f"GitHub evidence for {unread} matching issue(s) could "
                            "not be read, so the search cannot tell whether one was "
                            "ready. No issue was selected."
                        )
                        + _exclusion_summary(counts),
                        "reasonCode": "github_evidence_unavailable",
                    }
                if any(
                    counts.get("rejectionCounts", {}).get(reason)
                    for reason in RESERVATION_EXCLUSIONS
                ):
                    return None, {
                        **evidence,
                        "disposition": "idle",
                        "summary": idle + _exclusion_summary(counts),
                        "reasonCode": "unresolved_issue_attempts",
                    }
                if authenticated_user is not None:
                    # Retry history, not author scope, blocked candidates that
                    # already passed the author check.
                    retry_blocked = any(
                        counts.get("rejectionCounts", {}).get(reason)
                        for reason in RETRY_EVIDENCE_EXCLUSIONS
                    )
                    return None, {
                        **evidence,
                        "disposition": "idle",
                        "summary": idle
                        + (
                            _exclusion_summary(counts)
                            + " Only issues created by the authenticated search "
                            "account were considered."
                            if counts.get("rejectionCounts")
                            else " No open issue created by the authenticated "
                            "search account matched."
                        )
                        + " No other author's issue was selected.",
                        "reasonCode": "retry_history_exclusions"
                        if retry_blocked
                        else "no_eligible_self_authored_issue",
                    }
                return None, {
                    **evidence,
                    "disposition": "idle",
                    "summary": idle
                    + (_exclusion_summary(counts) or " No open issue matched."),
                }
    if authenticated_user is not None:
        return None, {
            **evidence,
            "error": (
                "No eligible GitHub issue created by the authenticated search account "
                "was found within the 500-candidate scan limit. No other author's "
                "issue was selected."
            )
            + _exclusion_summary(counts),
            "reasonCode": "no_eligible_self_authored_issue",
        }
    return None, {
        **evidence,
        "error": "No eligible GitHub issue found within the 500-candidate scan limit."
        + _exclusion_summary(counts),
        "reasonCode": "no_eligible_candidate",
    }
