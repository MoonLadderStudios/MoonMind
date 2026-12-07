"""ZAP web and API assessments on the ContainerJob contracts.

The upstream ZAP image runs one Automation Framework plan rendered here from
an admitted :class:`WebAssessment`, never from caller text. ``baseline``
crawls and checks passively, ``api`` imports an admitted definition and checks
passively, and ``active`` adds the active scanner at exactly its declared
strength. The worker writes the plan into the job's outputs and delivers an
identity's secret as a read-only file, so neither the plan nor argv holds it.
"""

from __future__ import annotations

import json
import re
from typing import Literal, Sequence
from urllib.parse import urljoin, urlsplit

from pydantic import Field

from moonmind.schemas.repository_scanner_models import (
    WEB_OUTPUT_FILES,
    WebAssessment,
    route_within,
)
from moonmind.security import known_issue_templates
from moonmind.security.assessments import Contract, Finding, Items, Text, content_key
from moonmind.security.repository_scanners import NativeResult
from moonmind.utils.logging import redact_sensitive_text

#: Deployment image source; ``ghcr.io/zaproxy/zaproxy:stable`` by default.
WEB_IMAGE_SOURCE_REF = "web-assessment"
PLAN_FILE = "plan.yaml"
CONTEXT = "moonmind"
API_INPUT = "api-definition"
API_FILES = {"openapi": "definition.json", "graphql": "schema.graphql"}
#: Read-only directory holding the identity secret as ``secret``.
CREDENTIAL_TARGET = "/run/moonmind-web-credential"
SECRET_ENV = "MOONMIND_WEB_SECRET"
#: The only Automation Framework jobs a plan may contain. No Nuclei, template
#: runner or caller script is reachable from an admission; the one script is
#: MoonMind's request guard.
PLAN_JOB_TYPES = frozenset(
    {
        "script",
        "passiveScan-config",
        "requestor",
        "openapi",
        "graphql",
        "spider",
        "spiderAjax",
        "passiveScan-wait",
        "report",
        "export",
        "activeScan",
    }
)
_STRENGTH = {"low": "Low", "medium": "Medium", "high": "High"}
# Arguments: output directory, the bearer site (``-`` for none), then the
# admitted requests per second. ZAP's network rate limiter applies that rate
# to every request it sends, so crawling, imports, authentication checks and
# attacks share one bound. The upstream image does not read proxy variables,
# so the admitted egress proxy is passed as ZAP's upstream proxy; the secret
# is read from its file only.
_LAUNCH = r"""out="$1"; bearer_site="$2"; rate="$3"; set -- \
  -config 'network.ratelimit.rules.rule(0).description=moonmind-admitted-rate' \
  -config 'network.ratelimit.rules.rule(0).enabled=true' \
  -config 'network.ratelimit.rules.rule(0).regex=true' \
  -config 'network.ratelimit.rules.rule(0).matchStr=.*' \
  -config "network.ratelimit.rules.rule(0).reqsPerSec=$rate"
case "${MOONMIND_EGRESS_PROXY:-}" in
http://*:3128)
  p="${MOONMIND_EGRESS_PROXY#http://}"
  set -- "$@" -config network.connection.httpProxy.enabled=true \
    -config "network.connection.httpProxy.host=${p%:*}" \
    -config "network.connection.httpProxy.port=${p##*:}" ;;
esac
if [ -r /run/moonmind-web-credential/secret ]; then
  MOONMIND_WEB_SECRET="$(cat /run/moonmind-web-credential/secret)"
  export MOONMIND_WEB_SECRET
  if [ "$bearer_site" != - ]; then
    ZAP_AUTH_HEADER=Authorization
    ZAP_AUTH_HEADER_VALUE="Bearer $MOONMIND_WEB_SECRET"
    ZAP_AUTH_HEADER_SITE="$bearer_site"
    export ZAP_AUTH_HEADER ZAP_AUTH_HEADER_VALUE ZAP_AUTH_HEADER_SITE
  fi
fi
exec zap.sh -cmd -autorun "$out/plan.yaml" "$@"
"""


#: The request guard's name and the unresolvable host it sends refused
#: requests to; the egress proxy refuses that host too.
GUARD_SCRIPT = "moonmind-request-guard"
DENIED_HOST = "request-denied.moonmind.invalid"
# ZAP contexts scope URLs only, while the spider, the AJAX spider's browser
# and active scan rules choose their own methods. Every request ZAP sends,
# from any component, passes this HTTP sender script first; one to the origin
# host outside the admitted routes and methods, or whose path has no canonical
# form, is redirected to DENIED_HOST. canonical() and within() mirror
# canonical_path() and route_within(), so a target cannot spell an excluded
# route past them.
_GUARD = """var SCOPE = %s;
var URI = Java.type("org.apache.commons.httpclient.URI");
var KNOWN_ISSUE_SENT = {};
var AMBIGUOUS_ESCAPES = {"2F": true, "5C": true, "3B": true, "00": true};
function canonical(path) {
  if (path.charAt(0) !== "/" || path.indexOf("\\\\") >= 0) return null;
  var pieces = path.split("%%");
  var text = pieces[0];
  for (var i = 1; i < pieces.length; i++) {
    var code = pieces[i].substring(0, 2);
    if (!/^[0-9A-Fa-f]{2}$/.test(code)) return null;
    code = code.toUpperCase();
    if (AMBIGUOUS_ESCAPES[code] === true) return null;
    var c = String.fromCharCode(parseInt(code, 16));
    text += (/^[A-Za-z0-9._~-]$/.test(c) ? c : "%%" + code) + pieces[i].substring(2);
  }
  var parts = text.split("/");
  var segments = [];
  for (var j = 0; j < parts.length; j++) {
    var segment = parts[j].split(";")[0];
    if (segment === "..") {
      if (segments.length === 0) return null;
      segments.pop();
    } else if (segment !== "" && segment !== ".") {
      segments.push(segment);
    }
  }
  return "/" + segments.join("/");
}
function lower(path) {
  return path.replace(/[A-Z]+/g, function (s) { return s.toLowerCase(); });
}
function within(path, prefix, ignoreCase) {
  path = canonical(path);
  prefix = canonical(prefix);
  if (path === null || prefix === null) return false;
  if (ignoreCase) {
    path = lower(path);
    prefix = lower(prefix);
  }
  return prefix === "/" || path === prefix || path.indexOf(prefix + "/") === 0;
}
function admitted(path, method) {
  var i;
  for (i = 0; i < SCOPE.exclusions.length; i++) {
    if (within(path, SCOPE.exclusions[i], true)) return false;
  }
  for (i = 0; i < SCOPE.routes.length; i++) {
    var route = SCOPE.routes[i];
    if (within(path, route.path, false) && route.methods.indexOf(method) >= 0) return true;
  }
  return false;
}
function sendingRequest(msg, initiator, helper) {
  var header = msg.getRequestHeader();
  var uri = header.getURI();
  var host = uri.getHost();
  if (SCOPE.knownIssuePaths) {
    var absolute = String(uri.toString());
    var exact = false;
    for (var j = 0; j < SCOPE.knownIssuePaths.length; j++) {
      if (absolute === SCOPE.origin + SCOPE.knownIssuePaths[j]) exact = true;
    }
    header.setHeader("Cookie", null);
    header.setHeader("Authorization", null);
    var sent = KNOWN_ISSUE_SENT[absolute] || 0;
    var subrequest = header.getHeader("X-Middleware-Subrequest");
    if (subrequest !== null) subrequest = String(subrequest);
    var expected = sent === 0 ? null : SCOPE.knownIssueHeader;
    if (!exact || String(header.getMethod()) !== "GET" || msg.getRequestBody().length() !== 0 ||
        String(header.getHeader("X-Nextjs-Data")) !== "1" || subrequest !== expected || sent >= 2) {
      header.setURI(new URI("http://" + SCOPE.denied + "/", true));
      return;
    }
    KNOWN_ISSUE_SENT[absolute] = sent + 1;
  }
  if (host === null || String(host).toLowerCase() !== SCOPE.host) return;
  var raw = uri.getEscapedPath();
  var path = raw === null || String(raw) === "" ? "/" : String(raw);
  if (canonical(path) === null) {
    header.setURI(new URI("http://" + SCOPE.denied + "/", true));
  } else if (!admitted(path, String(header.getMethod()).toUpperCase())) {
    header.setURI(new URI("http://" + SCOPE.denied + path, true));
  }
}
function responseReceived(msg, initiator, helper) {}
"""


def _guard_job(assessment: WebAssessment) -> dict:
    scope = {
        "host": urlsplit(assessment.origin).hostname,
        "routes": [{"path": r.path, "methods": r.methods} for r in assessment.routes],
        "exclusions": assessment.exclusions,
        "denied": DENIED_HOST,
    }
    if assessment.mode == "known-issues":
        scope.update(
            origin=assessment.origin,
            knownIssuePaths=assessment.start_paths,
            knownIssueHeader=known_issue_templates.SUBREQUEST,
        )
    return {
        "type": "script",
        "parameters": {
            "action": "add",
            "type": "httpsender",
            "engine": "ECMAScript : Graal.js",
            "name": GUARD_SCRIPT,
            "inline": _GUARD % json.dumps(scope, sort_keys=True),
        },
    }


def _url_regex(origin: str, prefix: str) -> str:
    # Java regex over the whole URL: the prefix itself or below it.
    base = origin if prefix == "/" else origin + prefix
    return rf"\Q{base}\E(?:[/?#].*)?"


def _minutes(seconds: float) -> int:
    return max(1, int(seconds // 60))


def build_web_assessment_plan(assessment: WebAssessment) -> dict:
    """The Automation Framework plan for one admitted assessment.

    Deterministic, and free of secrets: an identity's password is the
    ``${MOONMIND_WEB_SECRET}`` placeholder ZAP resolves from its environment.
    The passive report and messages are written before any active test, so
    a timeout or cancellation during active testing keeps checked evidence.
    """
    a = assessment
    origin = a.origin
    out = f"/outputs/{a.output_directory}"
    identity = a.identity
    user = (
        {"user": identity.name}
        if identity is not None and identity.method == "form"
        else {}
    )
    context: dict = {
        "name": CONTEXT,
        "urls": [origin + path for path in a.start_paths],
        "includePaths": [_url_regex(origin, r.path) for r in a.routes],
        "excludePaths": [_url_regex(origin, e) for e in a.exclusions],
    }
    if identity is not None and identity.method == "form":
        login = origin + identity.login_path
        context["authentication"] = {
            "method": "form",
            "parameters": {
                "loginPageUrl": login,
                "loginRequestUrl": login,
                "loginRequestBody": (
                    f"{identity.username_field}={{%username%}}"
                    f"&{identity.password_field}={{%password%}}"
                ),
            },
            # Login answers are often bodiless redirects, so the session is
            # checked by polling the verification route.
            "verification": {
                "method": "poll",
                "loggedInRegex": rf"\Q{identity.logged_in_marker}\E",
                "pollUrl": origin + identity.verification_path,
                "pollFrequency": 20,
                "pollUnits": "requests",
            },
        }
        context["sessionManagement"] = {"method": "cookie"}
        context["users"] = [
            {
                "name": identity.name,
                "credentials": {
                    "username": identity.username,
                    "password": "${" + SECRET_ENV + "}",
                },
            }
        ]
    budget = a.timeout_seconds
    discovery_minutes = _minutes(budget * 0.3 / max(1, len(a.discovery)))
    jobs: list[dict] = [
        _guard_job(a),
        {
            "type": "passiveScan-config",
            "parameters": {"scanOnlyInScope": True, "maxAlertsPerRule": 10},
        },
    ]
    if identity is not None:
        # Anonymous first, then as the identity: authentication is checked
        # against the verification route rather than assumed.
        verify = [{"url": origin + identity.verification_path, "method": "GET"}]
        jobs.append(
            {"type": "requestor", "name": "verify-anonymous", "requests": verify}
        )
        jobs.append(
            {
                "type": "requestor",
                "name": "verify-identity",
                "parameters": dict(user),
                "requests": verify,
            }
        )
    if a.mode == "known-issues":
        jobs.append(
            {
                "type": "requestor",
                "name": "curated-known-issues",
                "requests": known_issue_templates.requests(origin, a.start_paths),
            }
        )
    api = a.api_definition
    if api is not None:
        path = f"/inputs/{API_INPUT}/{API_FILES[api.format]}"
        if api.format == "openapi":
            jobs.append(
                {
                    "type": "openapi",
                    "parameters": {
                        "apiFile": path,
                        "targetUrl": origin,
                        "context": CONTEXT,
                        **user,
                    },
                }
            )
        else:
            jobs.append(
                {
                    "type": "graphql",
                    "parameters": {
                        "endpoint": origin + api.endpoint_path,
                        "schemaFile": path,
                    },
                }
            )
    for method in a.discovery:
        if method == "spider":
            jobs.append(
                {
                    "type": "spider",
                    "parameters": {
                        "context": CONTEXT,
                        **user,
                        "maxDuration": discovery_minutes,
                        "maxDepth": a.max_depth,
                        "maxChildren": a.max_children,
                        "threadCount": 1,
                        # Crawling follows links; submitting forms is an
                        # application action reserved for active mode, and
                        # the guard refuses posts to routes without POST.
                        "postForm": a.mode == "active"
                        and any("POST" in r.methods for r in a.routes),
                        "parseRobotsTxt": False,
                        "parseSitemapXml": False,
                    },
                }
            )
        else:
            jobs.append(
                {
                    "type": "spiderAjax",
                    "parameters": {
                        "context": CONTEXT,
                        **user,
                        "maxDuration": discovery_minutes,
                        "maxCrawlDepth": a.max_depth,
                        "numberOfBrowsers": 1,
                        "browserId": "firefox-headless",
                        "inScopeOnly": True,
                        "randomInputs": False,
                    },
                }
            )
    passive_wait = {
        "type": "passiveScan-wait",
        "parameters": {"maxDuration": _minutes(budget * 0.1)},
    }
    jobs.append(passive_wait)
    if a.mode == "active":
        jobs.extend(_reports(a, out, passive=True))
        strength = _STRENGTH[a.active_strength]
        jobs.append(
            {
                "type": "activeScan",
                "parameters": {
                    "context": CONTEXT,
                    **user,
                    "maxScanDurationInMins": _minutes(budget * 0.4),
                    "maxRuleDurationInMins": _minutes(budget * 0.1),
                    "threadPerHost": 1,
                    "handleAntiCSRFTokens": True,
                },
                # Intensity is exactly the admitted strength, never inferred.
                "policyDefinition": {
                    "defaultStrength": strength,
                    "defaultThreshold": "Medium",
                },
            }
        )
        jobs.append(dict(passive_wait))
    jobs.extend(_reports(a, out, passive=False))
    return {
        "env": {
            "contexts": [context],
            "parameters": {
                # An error, such as a guard ZAP cannot load, ends the plan
                # before further requests; the reports still run.
                "failOnError": True,
                "failOnWarning": False,
                "continueOnFailure": True,
                "progressToStdout": True,
            },
        },
        "jobs": jobs,
    }


def _reports(a: WebAssessment, out: str, *, passive: bool) -> list[dict]:
    report, messages = (
        ("passive-report", "passive-messages") if passive else ("report", "messages")
    )
    return [
        {
            "type": "report",
            "alwaysRun": True,
            "parameters": {
                "template": "traditional-json-plus",
                "reportDir": out,
                "reportFile": WEB_OUTPUT_FILES[report],
                "reportTitle": f"MoonMind {a.mode} web assessment",
            },
        },
        {
            "type": "export",
            "alwaysRun": True,
            "parameters": {
                "context": CONTEXT,
                "type": "har",
                # Crawl, verification and attack messages, not only history.
                "source": "all",
                "fileName": f"{out}/{WEB_OUTPUT_FILES[messages]}",
            },
        },
    ]


def render_web_assessment_plan(assessment: WebAssessment) -> bytes:
    """Plan bytes; JSON is valid YAML and keeps the rendering canonical."""
    return (
        json.dumps(build_web_assessment_plan(assessment), indent=1, sort_keys=True)
        + "\n"
    ).encode()


def _bearer_site(assessment: WebAssessment) -> str:
    identity = assessment.identity
    if identity is None or identity.method != "bearer":
        return "-"
    # ZAP adds the header when the request's host name, without its port,
    # contains this value; egress reaches only the origin's port.
    return urlsplit(assessment.origin).hostname


def build_web_assessment_job(
    assessment: WebAssessment, *, image_source_ref: str = WEB_IMAGE_SOURCE_REF
) -> dict:
    """Workload only; admission stamps the workspace and scope authority."""
    api = assessment.api_definition
    return {
        "imageSourceRef": image_source_ref,
        "webAssessment": assessment.model_dump(mode="json", by_alias=True),
        "inputAttachments": (
            [
                {
                    "name": API_INPUT,
                    "artifactRef": api.input_artifact_ref,
                    "fileName": API_FILES[api.format],
                    "maxBytes": api.max_bytes,
                }
            ]
            if api is not None
            else []
        ),
        "entrypoint": ["sh"],
        "command": [
            "-c",
            _LAUNCH,
            "moonmind-web-assessment",
            f"/outputs/{assessment.output_directory}",
            _bearer_site(assessment),
            str(assessment.max_requests_per_second),
        ],
        "networkMode": "bridge",
        "egressPolicyRef": assessment.egress_policy_ref,
        "workdir": "/workspace",
        "resources": {"cpuMillis": 2000, "memoryMiB": 4096, "pids": 512},
        # ZAP's own plan budget ends first; the margin covers its startup.
        "timeoutSeconds": assessment.timeout_seconds + 120,
        "outputs": assessment.outputs(),
    }


def validate_web_assessment_job(spec) -> None:
    """Rechecked wherever a spec is decoded: admission, persistence, worker."""
    assessment = getattr(spec, "web_assessment", None)
    if assessment is None:
        return
    if (
        spec.repository_scan is not None
        or spec.feed_refresh is not None
        or spec.image_assessment is not None
        or spec.workload_profile is not None
    ):
        raise ValueError("web assessment is its own workload")
    if spec.image_source_ref is None:
        raise ValueError("web assessment uses a deployment-owned ZAP image")
    if spec.input_attachments is None:
        raise ValueError("web assessment never mounts the live workspace")
    canonical = build_web_assessment_job(
        assessment, image_source_ref=spec.image_source_ref
    )
    for field, expected in (
        ("entrypoint", canonical["entrypoint"]),
        ("command", canonical["command"]),
        ("network_mode", canonical["networkMode"]),
        ("egress_policy_ref", canonical["egressPolicyRef"]),
        ("workdir", "/workspace"),
        ("environment", []),
        ("caches", []),
        ("service_ref", None),
        ("registry_credential_ref", None),
        ("timeout_seconds", canonical["timeoutSeconds"]),
    ):
        if getattr(spec, field) != expected:
            raise ValueError("web assessment workload differs from its admission")
    for field, key in (
        ("input_attachments", "inputAttachments"),
        ("outputs", "outputs"),
    ):
        items = getattr(spec, field)
        model = type(items[0]) if items else None
        actual = [v.model_dump(by_alias=True) for v in items]
        expected = [
            model.model_validate(item).model_dump(by_alias=True) if model else item
            for item in canonical[key]
        ]
        if actual != expected:
            raise ValueError("web assessment mounts differ from its admission")


def origin_endpoint(assessment: WebAssessment) -> tuple[str, str, int]:
    scheme, _, rest = assessment.origin.partition("://")
    host, _, port = rest.partition(":")
    return scheme, host, int(port) if port else (443 if scheme == "https" else 80)


def web_policy_admits(policy, assessment: WebAssessment) -> bool:
    """Egress reaches only admitted live targets, including this origin.

    Network permission is necessary, not sufficient: what the job may do to
    the application is the scope's action class, checked separately.
    """
    scheme, host, port = origin_endpoint(assessment)
    return all(d.purpose == "live-target" for d in policy.destinations) and any(
        (d.host, d.port, d.protocol) == (host, port, scheme)
        for d in policy.destinations
    )


def path_admitted(assessment: WebAssessment, path: str, method: str = "GET") -> bool:
    """Whether a request path and method fall inside the admitted routes."""
    return not any(
        route_within(path, e, ignore_case=True) for e in assessment.exclusions
    ) and any(
        route_within(path, r.path) and method in r.methods for r in assessment.routes
    )


# -- evidence ---------------------------------------------------------------

#: Headers whose values are credentials or session state in either direction.
SENSITIVE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie"}
)
EXCERPT_BYTES = 1024
INTERPRETATION = (
    "ZAP findings are scanner observations about the routes and identity "
    "listed in coverage. They do not establish exploitability, and routes "
    "outside coverage were not examined."
)
#: Findings go to these Skills for review; review grants no target authority.
REVIEW_SKILLS = ("security-investigate", "security-remediate")
_RISK = {"0": "informational", "1": "low", "2": "medium", "3": "high"}


class WebEvidenceError(ValueError):
    """A bounded diagnostic code; never carries report text."""


class WebFinding(Contract):
    finding_id: Text
    rule_id: Text
    name: Text
    risk: Literal["informational", "low", "medium", "high"]
    confidence: Text
    phase: Literal["passive", "active"]
    target: Text
    route: Text
    method: Text
    identity: Text
    parameter: Text | None = None
    evidence_excerpt: Text | None = None
    request_excerpt: Text | None = None
    response_excerpt: Text | None = None
    reproduction: Text


class WebAuthentication(Contract):
    identity: Text
    method: Literal["form", "bearer"]
    status: Literal["verified", "failed", "unsupported", "not_attempted"]
    anonymous_compared: bool
    reason: Text | None = None


class KnownIssueProvenance(Contract):
    reference: Text
    template_id: Text
    rule_id: Text
    origin: Text
    license: Text
    author: Text
    impact: Text
    applicable_targets: Text
    sha256: Text
    matcher: Text


class KnownIssueCoverage(Contract):
    template_id: Text
    route: Text
    execution: Literal["executed", "skipped", "failed"]
    outcome: Literal["match", "negative", "incomplete"]
    reason: Text
    evidence_refs: Items = Field(default_factory=list)


class WebCoverage(Contract):
    templates: list[KnownIssueCoverage] = Field(default_factory=list, max_length=16)
    discovered_routes: Items = Field(default_factory=list)
    tested_routes: Items = Field(default_factory=list)
    untested_routes: Items = Field(default_factory=list)
    unreachable_routes: Items = Field(default_factory=list)
    inaccessible_routes: Items = Field(default_factory=list)
    denied_requests: Items = Field(default_factory=list)
    passive_checks: bool = False
    active_checks: bool = False
    authentication: WebAuthentication | None = None


class WebExecution(Contract):
    state: Literal["succeeded", "failed", "timed_out", "canceled"]
    exit_code: int | None = None
    #: ZAP's own plan outcome, separate from container or transport failure.
    plan: Literal["completed", "warnings", "errors", "not_completed"]
    version: Text | None = None


class WebAssessmentSummary(Contract):
    schema_version: Literal["web-assessment/v1"] = "web-assessment/v1"
    tool: Literal["zap"] = "zap"
    template_provenance: list[KnownIssueProvenance] = Field(
        default_factory=list, max_length=1
    )
    admission: WebAssessment
    action_class: Text
    execution: WebExecution
    result: NativeResult
    findings: list[WebFinding] = Field(default_factory=list, max_length=4096)
    coverage: WebCoverage
    status: Literal["complete", "partial"]
    limitations: Items
    plan_ref: Text | None = None
    native_ref: Text | None = None
    messages_ref: Text | None = None
    review_skills: Items = Field(default_factory=lambda: list(REVIEW_SKILLS))
    #: Alerts are evidence only: nothing mutates, fixes or publishes on them.
    target_actions: Literal["none"] = "none"
    interpretation: Text = INTERPRETATION
    verification: Literal["not_performed"] = "not_performed"


def interpret_exit(exit_code: int | None, terminal_state: str) -> WebExecution:
    """ZAP's ``-autorun`` exit codes: 0 ran, 1 plan errors, 2 plan warnings.

    Anything else, and every timeout or cancellation, is a container or
    transport outcome; findings never come from the exit code.
    """
    state = (
        terminal_state
        if terminal_state in {"succeeded", "timed_out", "canceled"}
        else "failed"
    )
    plan = "not_completed"
    if state not in {"timed_out", "canceled"}:
        plan = {0: "completed", 1: "errors", 2: "warnings"}.get(
            exit_code, "not_completed"
        )
        # A non-zero plan code is a finished plan, not a failed container.
        state = "succeeded" if plan != "not_completed" else "failed"
    return WebExecution(state=state, exitCode=exit_code, plan=plan)


class _Scrubber:
    def __init__(self, secrets: Sequence[str]):
        self.secrets = [s for s in secrets if s]

    def text(self, value, limit: int | None = None) -> str:
        if not isinstance(value, str):
            value = "" if value is None else str(value)
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        value = redact_sensitive_text(value)
        if limit is not None and len(value.encode()) > limit:
            value = value.encode()[:limit].decode(errors="ignore") + "…"
        return value

    def header_block(self, value, limit: int) -> str:
        lines = []
        for line in self.text(value).splitlines():
            name, sep, _ = line.partition(":")
            if sep and name.strip().lower() in SENSITIVE_HEADERS:
                line = f"{name}: [REDACTED]"
            lines.append(line)
        return self.text("\n".join(lines), limit)


def _load(body: bytes | None, kind: str):
    if body is None:
        return None
    try:
        value = json.loads(body)
    except (ValueError, RecursionError, UnicodeDecodeError) as exc:
        raise WebEvidenceError(f"{kind}_malformed") from exc
    if not isinstance(value, dict):
        raise WebEvidenceError(f"{kind}_malformed")
    return value


def _objects(value, kind: str) -> list[dict]:
    """A list of JSON objects; anything else is malformed evidence."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise WebEvidenceError(f"{kind}_malformed")
    return value


def _object(value, kind: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WebEvidenceError(f"{kind}_malformed")
    return value


def _alerts(report: dict | None) -> list[tuple[dict, dict]]:
    if report is None:
        return []
    sites = report.get("site")
    if not isinstance(sites, list):
        raise WebEvidenceError("report_malformed")
    rows = []
    for site in sites:
        if not isinstance(site, dict) or not isinstance(site.get("alerts"), list):
            raise WebEvidenceError("report_malformed")
        for alert in site["alerts"]:
            if not isinstance(alert, dict) or not isinstance(
                alert.get("instances", []), list
            ):
                raise WebEvidenceError("report_malformed")
            for instance in alert.get("instances", []):
                if isinstance(instance, dict):
                    rows.append((alert, instance))
    return rows


def _split(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    return origin, parts.path or "/"


def sanitize_report(body: bytes, secrets: Sequence[str], limit: int) -> bytes:
    """Native ZAP JSON with credentials removed and bodies bounded."""
    scrub = _Scrubber(secrets)
    report = _load(body, "report")
    for site in _objects(report.get("site"), "report"):
        for alert in _objects(site.get("alerts"), "report"):
            for instance in _objects(alert.get("instances"), "report"):
                for key in ("request-header", "response-header"):
                    if key in instance:
                        instance[key] = scrub.header_block(instance[key], 4096)
                for key in ("request-body", "response-body"):
                    if key in instance:
                        instance[key] = scrub.text(instance[key], EXCERPT_BYTES)
    safe = _scrub_tree(report, scrub)
    payload = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode()
    if len(payload) > limit:
        raise WebEvidenceError("report_exceeds_bound")
    return payload


def sanitize_messages(body: bytes, secrets: Sequence[str], limit: int) -> bytes:
    """HAR without credentials, session values, login bodies or large content."""
    scrub = _Scrubber(secrets)
    har = _load(body, "messages")
    entries = _object(har.get("log"), "messages").get("entries")
    if not isinstance(entries, list):
        raise WebEvidenceError("messages_malformed")
    for entry in _objects(entries, "messages"):
        request = _object(entry.get("request"), "messages")
        response = _object(entry.get("response"), "messages")
        for message in (request, response):
            for header in _objects(message.get("headers"), "messages"):
                if str(header.get("name", "")).lower() in SENSITIVE_HEADERS:
                    header["value"] = "[REDACTED]"
            for cookie in _objects(message.get("cookies"), "messages"):
                cookie["value"] = "[REDACTED]"
        post = _object(request.get("postData"), "messages")
        if post:
            # Form posts carry credentials; only their shape is retained.
            post["text"] = "[REDACTED]" if post.get("text") else ""
            for param in _objects(post.get("params"), "messages"):
                param["value"] = "[REDACTED]"
        content = _object(response.get("content"), "messages")
        if "text" in content:
            content["text"] = scrub.text(content["text"], EXCERPT_BYTES)
    safe = _scrub_tree(har, scrub)
    payload = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode()
    if len(payload) > limit:
        raise WebEvidenceError("messages_exceed_bound")
    return payload


def _scrub_tree(value, scrub: _Scrubber):
    if isinstance(value, str):
        return scrub.text(value)
    if isinstance(value, list):
        return [_scrub_tree(item, scrub) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_tree(item, scrub) for key, item in value.items()}
    return value


def _entries(har: dict | None) -> list[dict]:
    if har is None:
        return []
    entries = (har.get("log") or {}).get("entries")
    if not isinstance(entries, list):
        raise WebEvidenceError("messages_malformed")
    return [e for e in entries if isinstance(e, dict)]


def _header(message: dict, name: str) -> str | None:
    for header in message.get("headers") or []:
        if str(header.get("name", "")).lower() == name:
            return str(header.get("value", ""))
    return None


def summarize_web_assessment(
    assessment: WebAssessment,
    *,
    report: bytes | None,
    messages: bytes | None,
    passive_report: bytes | None,
    passive_messages: bytes | None,
    exit_code: int | None,
    terminal_state: str,
    native_ref: str | None = None,
    messages_ref: str | None = None,
    plan_ref: str | None = None,
    limitations: Sequence[str] = (),
) -> WebAssessmentSummary:
    """What was tested, as which identity, and what ZAP observed there.

    Native files are the already-sanitized retained copies. Anything missing,
    malformed, unreachable, denied or unauthenticated makes the result
    partial; it never becomes a clean result.
    """
    a = assessment
    limits = list(limitations)
    execution = interpret_exit(exit_code, terminal_state)
    if execution.state != "succeeded":
        limits.append(f"container_job_{execution.state}")
    if execution.plan != "completed":
        limits.append(f"zap_plan_{execution.plan}")

    def parsed(body, kind):
        try:
            return _load(body, kind)
        except WebEvidenceError as exc:
            limits.append(str(exc))
            return None

    final_report = parsed(report, "report")
    final_messages = parsed(messages, "messages")
    early_report = parsed(passive_report, "passive_report")
    early_messages = parsed(passive_messages, "passive_messages")
    if final_report is None:
        limits.append("final_report_unavailable")
    if final_messages is None:
        limits.append("messages_unavailable")
    native_version = (final_report or early_report or {}).get("@version")
    if isinstance(native_version, str) and re.fullmatch(
        r"[0-9][0-9A-Za-z.+-]{0,63}", native_version
    ):
        execution = execution.model_copy(update={"version": native_version})
    try:
        final_alerts = _alerts(final_report)
        early_alerts = _alerts(early_report)
    except WebEvidenceError as exc:
        limits.append(str(exc))
        final_alerts, early_alerts = [], []
    if a.mode == "active" and early_report is None:
        limits.append("passive_report_unavailable")
    stopped_early = False
    for native in (early_report, final_report):
        if native is None:
            continue
        if native.get("afPlanErrors"):
            limits.append("zap_plan_errors")
        if native.get("afPlanWarns"):
            limits.append("zap_plan_warnings")
        stopped = native.get("stoppingInsight")
        if isinstance(stopped, dict):
            stopped_early = True
            # ZAP ended the plan early, for example on authentication failures.
            limits.append(
                f"zap_stopped:{_bounded(stopped.get('key'), 64) or 'unknown'}"
            )
    try:
        # The passive export holds every exchanged message, including the
        # anonymous and identity verification requests, in order.
        entries = _entries(early_messages) + _entries(final_messages)
    except WebEvidenceError as exc:
        limits.append(str(exc))
        entries = []
    identity = a.identity
    actor = identity.name if identity is not None else "anonymous"

    # Execution-wide failures invalidate every negative. Route-local failures
    # below must not erase independent, supported observations on other routes.
    template_execution_incomplete = (
        bool(limits) or stopped_early or execution.version is None
    )

    # Coverage from the messages ZAP actually exchanged.
    discovered, tested, unreachable, inaccessible = set(), set(), set(), set()
    denied, challenges = set(), set()
    for entry in entries:
        request = entry.get("request") or {}
        response = entry.get("response") or {}
        method = str(request.get("method", "GET")).upper()
        origin, path = _split(str(request.get("url", "")))
        status = response.get("status") or 0
        route = f"{method} {path}"
        if origin != a.origin:
            denied.add(f"off-origin {method} {origin}")
            continue
        if not path_admitted(a, path, method):
            denied.add(f"unadmitted {route}")
            continue
        discovered.add(route)
        if not isinstance(status, int) or status == 0 or status in {502, 503, 504}:
            unreachable.add(route)
            continue
        tested.add(route)
        if status in {401, 403}:
            inaccessible.add(route)
            scheme = (_header(response, "www-authenticate") or "").split(" ")[0]
            if scheme:
                challenges.add(scheme.lower())
        location = _header(response, "location")
        if a.mode != "known-issues" and 300 <= status < 400 and location:
            target_origin, target_path = _split(urljoin(a.origin + path, location))
            if target_origin != a.origin or not path_admitted(a, target_path):
                denied.add(f"redirect {route} -> {target_origin}{target_path}")
            else:
                discovered.add(f"GET {target_path}")
    # ZAP also exports unsent site-tree nodes, such as folders above crawled
    # pages; only a route with no answer at or below it is unreachable.
    unreachable = {
        route
        for route in unreachable
        if not any(
            t.split(" ", 1)[0] == route.split(" ", 1)[0]
            and route_within(t.split(" ", 1)[1], route.split(" ", 1)[1])
            for t in tested
        )
    }
    if denied:
        limits.append("out_of_scope_requests_denied")
    if unreachable:
        limits.append("routes_unreachable")
    if inaccessible:
        limits.append("routes_inaccessible")
    if not tested:
        limits.append("no_routes_tested")
    untested = [
        r.path
        for r in a.routes
        if not any(route_within(t.split(" ", 1)[1], r.path) for t in tested)
    ]
    if untested:
        limits.append("admitted_routes_untested")

    authentication = None
    if identity is not None:
        try:
            # The final export holds every message in the order it was sent,
            # so verification checks during active testing count too; the
            # passive export stands in when active testing never finished.
            exchanged = _entries(
                final_messages if final_messages is not None else early_messages
            )
        except WebEvidenceError:
            exchanged = []
        # Unsent site-tree nodes carry no response and prove nothing, and
        # attacks on the route alter its query.
        verify_responses = [
            e.get("response") or {}
            for e in exchanged
            if (e.get("response") or {}).get("status")
            for url in [str((e.get("request") or {}).get("url", ""))]
            if _split(url) == (a.origin, identity.verification_path)
            and not urlsplit(url).query
            and str((e.get("request") or {}).get("method", "GET")).upper() == "GET"
        ]
        authentication = _authentication(identity, verify_responses, challenges)
        if authentication.status != "verified":
            limits.append(f"authentication_{authentication.status}")

    # Findings, attributed to target, route, method, identity and rule.
    passive_keys = {
        (alert.get("pluginid"), inst.get("uri"), inst.get("method"), inst.get("param"))
        for alert, inst in early_alerts
    }
    findings: dict[str, WebFinding] = {}
    native: dict[str, Finding] = {}
    reproduce = native_ref or "unavailable"
    alerts = early_alerts + [
        (alert, inst)
        for alert, inst in final_alerts
        if (
            alert.get("pluginid"),
            inst.get("uri"),
            inst.get("method"),
            inst.get("param"),
        )
        not in passive_keys
    ]
    for index, (alert, inst) in enumerate(alerts):
        origin, path = _split(str(inst.get("uri", "")))
        method = str(inst.get("method", "GET")).upper()
        if origin != a.origin or not path_admitted(a, path, method):
            denied.add(f"finding outside scope {method} {origin}{path}")
            continue
        rule = str(alert.get("pluginid") or alert.get("alertRef") or "unknown")
        key = (
            alert.get("pluginid"),
            inst.get("uri"),
            inst.get("method"),
            inst.get("param"),
        )
        phase = (
            "active" if a.mode == "active" and key not in passive_keys else "passive"
        )
        row = Finding(
            source="web",
            tool="zap",
            ruleId=rule,
            asset=a.origin,
            nativeId=content_key([rule, method, path, inst.get("param") or "", actor]),
            evidenceRefs=[reproduce],
        )
        native[row.finding_id] = row
        findings[row.finding_id] = WebFinding(
            findingId=row.finding_id,
            ruleId=rule,
            name=_bounded(alert.get("alert") or alert.get("name") or rule, 256),
            risk=_RISK.get(str(alert.get("riskcode")), "informational"),
            confidence=_bounded(alert.get("confidence") or "unknown", 64),
            phase=phase,
            target=a.origin,
            route=path,
            method=method,
            identity=actor,
            parameter=_bounded(inst.get("param"), 256),
            evidenceExcerpt=_bounded(inst.get("evidence"), 256),
            requestExcerpt=_bounded(inst.get("request-header"), EXCERPT_BYTES),
            responseExcerpt=_bounded(inst.get("response-body"), EXCERPT_BYTES),
            reproduction=f"{reproduce}#alert/{rule}/{index}",
        )
    template_coverage = []
    template_provenance = []
    if a.mode == "known-issues":
        if execution.version is None:
            limits.append("template_engine_version_unavailable")
        manifest = known_issue_templates.provenance()
        template_provenance.append(
            KnownIssueProvenance(
                templateId=manifest["id"],
                ruleId=manifest["ruleId"],
                origin=manifest["origin"],
                reference=manifest["reference"],
                license=manifest["license"],
                author=manifest["author"],
                impact=manifest["impact"],
                applicableTargets=manifest["applicableTargets"],
                sha256=manifest["sha256"],
                matcher=manifest["matcher"],
            )
        )
        for path in a.start_paths:
            outcome, reason, indices = known_issue_templates.observe(
                a.origin, path, entries
            )
            if outcome == "negative" and template_execution_incomplete:
                outcome, reason = "incomplete", "execution_incomplete"
            if not messages_ref:
                outcome, reason = "incomplete", "retained_messages_unavailable"
            if outcome == "incomplete":
                limits.append(f"template_incomplete:{manifest['id']}:{path}:{reason}")
            refs = (
                [f"{messages_ref}#log/entries/{i}" for i in indices]
                if messages_ref
                else []
            )
            template_coverage.append(
                KnownIssueCoverage(
                    templateId=manifest["id"],
                    route=path,
                    outcome=outcome,
                    reason=reason,
                    execution=(
                        "executed"
                        if outcome != "incomplete"
                        else ("failed" if indices else "skipped")
                    ),
                    evidenceRefs=refs,
                )
            )
            if outcome == "match":
                row = Finding(
                    source="web",
                    tool="zap",
                    ruleId=manifest["ruleId"],
                    asset=a.origin,
                    nativeId=content_key([manifest["id"], "GET", path, actor]),
                    evidenceRefs=[messages_ref],
                )
                native[row.finding_id] = row
                findings[row.finding_id] = WebFinding(
                    findingId=row.finding_id,
                    ruleId=manifest["ruleId"],
                    name="Possible Next.js middleware authorization bypass",
                    risk="high",
                    confidence="request-pair match; exploitability unconfirmed",
                    phase="active",
                    target=a.origin,
                    route=path,
                    method="GET",
                    identity=actor,
                    evidenceExcerpt=reason,
                    reproduction=refs[-1],
                )
    coverage = WebCoverage(
        templates=template_coverage,
        discoveredRoutes=sorted(discovered),
        testedRoutes=sorted(tested),
        untestedRoutes=untested,
        unreachableRoutes=sorted(unreachable),
        inaccessibleRoutes=sorted(inaccessible),
        deniedRequests=sorted(denied)[:4096],
        passiveChecks=early_report is not None or final_report is not None,
        activeChecks=(
            a.mode == "active"
            and final_report is not None
            and execution.plan in {"completed", "warnings"}
            and not stopped_early
        ),
        authentication=authentication,
    )
    limits = sorted(set(limits))
    status = "partial" if limits else "complete"
    result = NativeResult(
        execution=execution.state,
        coverage=status,
        findings=list(native.values()),
        examinedAssets=[a.origin] if tested else [],
        unexaminedAssets=[] if tested else [a.origin],
        limitations=limits,
    )
    return WebAssessmentSummary(
        admission=a,
        templateProvenance=template_provenance,
        actionClass=a.action_class,
        execution=execution,
        result=result,
        findings=list(findings.values()),
        coverage=coverage,
        status=status,
        limitations=limits,
        planRef=plan_ref,
        nativeRef=native_ref,
        messagesRef=messages_ref,
    )


def _bounded(value, limit: int) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text.encode()) > limit:
        text = text.encode()[:limit].decode(errors="ignore")
    return text[:1024]


def _authentication(identity, responses: list[dict], challenges: set[str]):
    """The identity's verification requests must show its marker.

    A form identity's first request is anonymous and must not show it. A
    bearer header rides on every request, so all of its requests are the
    identity's and only the identity-specific marker proves the token
    worked. ZAP polls the same route to keep the session, so any later
    failure after a successful answer means the session ended.
    """
    marker = identity.logged_in_marker

    def answered(response) -> bool:
        status = response.get("status") or 0
        text = str((response.get("content") or {}).get("text") or "")
        return 200 <= status < 300 and marker in text

    def result(status, reason=None, compared=False):
        return WebAuthentication(
            identity=identity.name,
            method=identity.method,
            status=status,
            anonymousCompared=compared,
            reason=reason,
        )

    unsupported = challenges - {"bearer"} if identity.method == "bearer" else challenges
    if unsupported:
        return result(
            "unsupported", f"unsupported login challenge: {sorted(unsupported)[0]}"
        )
    if len(responses) < 2:
        return result(
            "not_attempted",
            "verification route was not requested anonymously and as the identity",
        )
    compared = identity.method == "form"
    anonymous, rest = (responses[0], responses[1:]) if compared else (None, responses)
    first = next((i for i, r in enumerate(rest) if answered(r)), None)
    if first is None:
        return result(
            "failed", "verification route did not answer for the identity", compared
        )
    if compared and answered(anonymous):
        return result("failed", "verification route also answers anonymously", True)
    if not all(answered(r) for r in rest[first + 1 :]):
        return result("failed", "session expired during the assessment", compared)
    return result("verified", None, compared)


_HTTP_METHODS = ("get", "head", "post", "put", "patch", "delete", "options")


def check_api_definition(assessment: WebAssessment, body: bytes) -> None:
    """An authorized definition may only describe admitted routes.

    Checked by the worker against the captured copy before ZAP imports it, so
    a definition naming another server, path or method cannot widen the job.
    """
    api = assessment.api_definition
    if api is None:
        return
    if len(body) > api.max_bytes:
        raise WebEvidenceError("api_definition_exceeds_bound")
    if api.format == "graphql":
        try:
            body.decode()
        except UnicodeDecodeError as exc:
            raise WebEvidenceError("api_definition_malformed") from exc
        return
    document = _load(body, "api_definition")
    if "swagger" in document:
        host = document.get("host")
        schemes = document.get("schemes") or [urlsplit(assessment.origin).scheme]
        if host is not None and any(
            f"{scheme}://{host}".lower() != assessment.origin for scheme in schemes
        ):
            raise WebEvidenceError("api_definition_out_of_scope")
        bases = [document.get("basePath") or "/"]
    else:
        servers = document.get("servers") or [{"url": "/"}]
        if not isinstance(servers, list):
            raise WebEvidenceError("api_definition_malformed")
        bases = []
        for server in servers:
            url = str(server.get("url", "")) if isinstance(server, dict) else ""
            if "{" in url:
                raise WebEvidenceError("api_definition_out_of_scope")
            origin, path = _split(urljoin(assessment.origin + "/", url))
            if origin != assessment.origin:
                raise WebEvidenceError("api_definition_out_of_scope")
            bases.append(path)
    paths = document.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise WebEvidenceError("api_definition_malformed")
    for base in bases:
        for path, operations in paths.items():
            if not isinstance(path, str) or not isinstance(operations, dict):
                raise WebEvidenceError("api_definition_malformed")
            # Templated segments stand for any value, so test the fixed prefix.
            full = (base.rstrip("/") + "/" + path.lstrip("/")).split("{", 1)[0]
            full = full.rstrip("/") or "/"
            for method in _HTTP_METHODS:
                if method in operations and not path_admitted(
                    assessment, full, method.upper()
                ):
                    raise WebEvidenceError("api_definition_out_of_scope")
