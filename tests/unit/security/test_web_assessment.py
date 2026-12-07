"""ZAP web and API assessment admission, plans and evidence (issue #5044)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from moonmind.config.container_backend_settings import (
    EGRESS_POLICIES_ENV_KEY,
    IMAGE_SOURCES_ENV_KEY,
    resolve_container_backend_settings,
)
from moonmind.schemas.container_job_models import (
    ContainerJobSpec,
    ContainerJobSubmitRequest,
)
from moonmind.schemas.repository_scanner_models import WebAssessment
from moonmind.security.egress_policy import parse_egress_policies
from moonmind.security.web_assessments import (
    DENIED_HOST,
    GUARD_SCRIPT,
    PLAN_JOB_TYPES,
    SECRET_ENV,
    build_web_assessment_job,
    build_web_assessment_plan,
    path_admitted,
    render_web_assessment_plan,
    web_policy_admits,
)

WORKSPACE = {"kind": "sandbox", "workspaceId": "web"}
ORIGIN = "http://app.example.test:8080"
SECRET = "synthetic-web-secret-5044"


def web(**overrides) -> WebAssessment:
    return WebAssessment.model_validate(
        {
            "mode": "baseline",
            "origin": ORIGIN,
            "routes": [
                {"path": "/", "methods": ["GET"]},
                {"path": "/login", "methods": ["GET", "POST"]},
                {"path": "/api", "methods": ["GET", "POST"]},
            ],
            "exclusions": ["/logout"],
            "egressPolicyRef": "web-target",
            **overrides,
        }
    )


FORM = {
    "name": "alice",
    "method": "form",
    "credentialRef": "secret://web/alice",
    "verificationPath": "/account",
    "loggedInMarker": "Signed in as alice",
    "loginPath": "/login",
    "username": "alice",
}
BEARER = {
    "name": "svc",
    "method": "bearer",
    "credentialRef": "secret://web/svc",
    "verificationPath": "/account",
    "loggedInMarker": "Signed in as svc",
}
OPENAPI = {"format": "openapi", "inputArtifactRef": "art_openapi"}


def jobs(plan: dict, kind: str) -> list[dict]:
    return [job for job in plan["jobs"] if job["type"] == kind]


def spec(assessment: WebAssessment, **overrides) -> dict:
    return {
        **build_web_assessment_job(assessment),
        "workspaceRef": WORKSPACE,
        **overrides,
    }


# -- schema ---------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "active"},  # no strength
        {"activeStrength": "low"},  # strength outside active mode
        {"mode": "api"},  # no definition
        {"apiDefinition": OPENAPI},  # baseline with a definition
        {"origin": "http://10.0.0.1"},
        {"origin": "http://app.example.test/path"},
        {"origin": "ftp://app.example.test"},
        {"startPaths": ["/logout"]},
        {"routes": [{"path": "/api"}]},  # start path "/" is not admitted
        {"exclusions": ["/"]},
        # Exclusions that canonically cover the whole origin.
        {"exclusions": ["/;x"]},
        {"exclusions": ["/x/%2e%2e"]},
        # An exclusion with no single meaning on the server would match
        # nothing, so it is refused at admission.
        {"exclusions": ["/a%2Fb"]},
        {"exclusions": ["/a%zz"]},
        {"routes": [{"path": "/../etc"}]},
        {"identity": {**FORM, "credentialRef": "plain-secret-value"}},
        {"identity": {**FORM, "loggedInMarker": None}},
        # A bearer header rides on every request, so only an identity-specific
        # marker can prove the token authenticated.
        {"identity": {**BEARER, "loggedInMarker": None}},
        {"identity": {**FORM, "verificationPath": "/logout"}},
        {"identity": {**FORM, "loginPath": "/"}},  # GET-only route
        {"discovery": []},
    ],
)
def test_schema_rejects_unscoped_or_ambiguous_assessments(overrides):
    with pytest.raises(ValueError):
        web(**overrides)


def test_route_validation_is_linear_and_unchanged():
    from moonmind.schemas.repository_scanner_models import web_route

    assert [web_route(v) for v in ("/", "/a", "/a/", "/a/b!c/d")] == [
        "/",
        "/a",
        "/a",
        "/a/b!c/d",
    ]
    for invalid in ("", "a", "//", "/a//b", "/a?b", "/" + "!" * 400 + "?"):
        with pytest.raises(ValueError):
            web_route(invalid)


def test_each_mode_requires_its_own_action_class():
    assert web().action_class == "web-passive"
    assert web(mode="api", apiDefinition=OPENAPI).action_class == "web-api"
    assert web(mode="active", activeStrength="low").action_class == "web-active"


# -- plan -----------------------------------------------------------------


def test_baseline_and_api_plans_never_run_the_active_scanner():
    for assessment in (web(), web(mode="api", apiDefinition=OPENAPI)):
        plan = build_web_assessment_plan(assessment)
        assert not jobs(plan, "activeScan")
        assert all(not job["parameters"]["postForm"] for job in jobs(plan, "spider"))
    api = build_web_assessment_plan(web(mode="api", apiDefinition=OPENAPI))
    (imported,) = jobs(api, "openapi")
    assert imported["parameters"]["apiFile"] == "/inputs/api-definition/definition.json"
    assert imported["parameters"]["targetUrl"] == ORIGIN


@pytest.mark.parametrize("strength", ["low", "medium", "high"])
def test_active_plan_uses_exactly_the_admitted_strength(strength):
    plan = build_web_assessment_plan(web(mode="active", activeStrength=strength))
    (active,) = jobs(plan, "activeScan")
    assert active["policyDefinition"]["defaultStrength"] == strength.capitalize()
    assert active["parameters"]["threadPerHost"] == 1
    # Passive evidence is written before any attack payload is sent.
    kinds = [job["type"] for job in plan["jobs"]]
    first_report = kinds.index("report")
    assert first_report < kinds.index("activeScan")
    assert plan["jobs"][first_report]["parameters"]["reportFile"] == (
        "passive-report.json"
    )


def test_every_request_passes_the_admitted_route_and_method_guard():
    assessment = web(mode="active", activeStrength="low", exclusions=["/logout"])
    plan = build_web_assessment_plan(assessment)
    # The guard is installed before any job sends a request.
    guard = plan["jobs"][0]
    assert (guard["type"], guard["parameters"]["type"]) == ("script", "httpsender")
    assert guard["parameters"]["name"] == GUARD_SCRIPT
    source = guard["parameters"]["inline"]
    scope = json.loads(source.split("\n", 1)[0].removeprefix("var SCOPE = ")[:-1])
    assert scope == {
        "host": "app.example.test",
        "routes": [
            {"path": "/", "methods": ["GET"]},
            {"path": "/login", "methods": ["GET", "POST"]},
            {"path": "/api", "methods": ["GET", "POST"]},
        ],
        "exclusions": ["/logout"],
        "denied": DENIED_HOST,
    }
    # A guard ZAP cannot load ends the plan; the reports still run.
    assert plan["env"]["parameters"]["failOnError"] is True
    assert all(
        job.get("alwaysRun")
        for job in plan["jobs"]
        if job["type"] in {"report", "export"}
    )


@pytest.mark.parametrize("methods, posts", [(["GET"], False), (["GET", "POST"], True)])
def test_active_crawl_posts_forms_only_where_a_route_admits_post(methods, posts):
    plan = build_web_assessment_plan(
        web(
            mode="active",
            activeStrength="low",
            routes=[{"path": "/", "methods": methods}],
        )
    )
    (spider,) = jobs(plan, "spider")
    assert spider["parameters"]["postForm"] is posts


def test_plan_runs_only_admitted_zap_jobs_without_templates():
    for assessment in (
        web(identity=FORM, discovery=["spider", "ajax-spider"]),
        web(mode="api", apiDefinition=OPENAPI),
        web(
            mode="active",
            activeStrength="high",
            apiDefinition={
                "format": "graphql",
                "inputArtifactRef": "art_graph",
                "endpointPath": "/api/graphql",
            },
        ),
    ):
        plan = build_web_assessment_plan(assessment)
        assert {job["type"] for job in plan["jobs"]} <= PLAN_JOB_TYPES
        # MoonMind's request guard is the only script.
        (guard,) = jobs(plan, "script")
        assert guard["parameters"]["name"] == GUARD_SCRIPT
        text = render_web_assessment_plan(assessment).decode().lower()
        for forbidden in ("nuclei", "template-catalog", "quickstart"):
            assert forbidden not in text


def test_plan_context_carries_scope_and_is_deterministic():
    assessment = web(identity=FORM, startPaths=["/", "/api"])
    plan = build_web_assessment_plan(assessment)
    (context,) = plan["env"]["contexts"]
    assert context["urls"] == [f"{ORIGIN}/", f"{ORIGIN}/api"]
    assert context["includePaths"] == [
        rf"\Q{ORIGIN}\E(?:[/?#].*)?",
        rf"\Q{ORIGIN}/login\E(?:[/?#].*)?",
        rf"\Q{ORIGIN}/api\E(?:[/?#].*)?",
    ]
    assert context["excludePaths"] == [rf"\Q{ORIGIN}/logout\E(?:[/?#].*)?"]
    assert render_web_assessment_plan(assessment) == render_web_assessment_plan(
        web(identity=FORM, startPaths=["/", "/api"])
    )
    json.loads(render_web_assessment_plan(assessment))


# -- canonical paths ---------------------------------------------------------

EXCLUDING = {"exclusions": ["/logout", "/account/delete"]}
#: Spellings a server can resolve to an excluded route.
EXCLUDED_SPELLINGS = [
    "/logout;jsessionid=ABC",
    "/%6cogout",
    "/%6Cogout",
    "/Logout",
    "/LOGOUT/now",
    "//logout",
    "/./logout",
    "/x/../logout",
    "/x/%2e%2e/logout",
    "/x/..;/logout",
    "/account/delete;jsessionid=ABC",
    "/account/%64elete",
    "/Account/Delete",
    "/account//delete",
    "/account/./delete",
    "/account/x/../delete/item",
    "//Account/./%64elete;x=1",
]
#: Paths whose meaning depends on the server: an escaped separator, parameter
#: delimiter or NUL, a backslash, a malformed escape, or a climb above the root.
AMBIGUOUS_PATHS = [
    "/a%2Fb",
    "/a%2fb",
    "/a%5Cb",
    "/a\\b",
    "/a%3Bb",
    "/a%00",
    "/a%zz",
    "/a%2",
    "/a%",
    "/..",
    "/../logout",
    "/x/%2e%2e/%2E%2E/admin",
]
#: Admitted routes compared canonically: path -> admitted. Routes stay case
#: sensitive and dot segments cannot climb out of them.
ROUTE_SCOPES = {
    "api": (
        {
            "routes": [{"path": "/api"}],
            "startPaths": ["/api"],
            "exclusions": ["/api/admin"],
        },
        {
            "/api/v1": True,
            "/%61pi/v1": True,
            "/api;v=1/v1": True,
            "//api/v1": True,
            "/api/x/../v1": True,
            "/API": False,
            "/apix": False,
            "/api/../admin": False,
            "/api/%2e%2e/admin": False,
            "/api/x/../../admin": False,
            "/api/./admin": False,
            "/api/Admin": False,
        },
    ),
    "encoded": (
        {
            "routes": [{"path": "/files/a%20b"}, {"path": "/caf%C3%A9"}],
            "startPaths": ["/files/a%20b"],
            "exclusions": [],
        },
        {
            "/files/a%20b": True,
            "/files/a%20b/c": True,
            "/%66iles/a%20b": True,
            "/caf%C3%A9": True,
            "/caf%c3%a9/menu": True,
            "/files/a%20c": False,
            "/files": False,
            "/caf%C3%A8": False,
            "/CAF%C3%A9": False,
        },
    ),
}
# commons-httpclient's getEscapedPath() returns the path as sent, escapes and
# dot segments intact; a WHATWG URL would resolve them before the guard ran.
_RAW_URI = r"""
class RawURI {
  constructor(value) {
    const parts = /^[a-z]+:\/\/([^/?#]*)([^?#]*)/.exec(value);
    this.value = value;
    this.host = parts[1].replace(/:[0-9]+$/, "");
    this.path = parts[2];
  }
  toString() { return this.value; }
  getHost() { return this.host; }
  getEscapedPath() { return this.path; }
}
var Java = {type: () => RawURI};
"""
_SEND = """
const rows = JSON.parse(process.argv[1]);
process.stdout.write(JSON.stringify(rows.map(([url, method]) => {
  let uri = new URI(url);
  const header = {getURI: () => uri, setURI: (value) => { uri = value; }, getMethod: () => method};
  sendingRequest({getRequestHeader: () => header}, 0, {});
  return uri.toString();
})));
"""


def run_guard(assessment: WebAssessment, driver: str, rows: list) -> list:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable; real script is qualified by upstream-image CI")
    plan = build_web_assessment_plan(assessment)
    guard = plan["jobs"][0]["parameters"]["inline"]
    result = subprocess.run(
        [node, "-e", _RAW_URI + guard + driver, json.dumps(rows)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def guard_admits(assessment: WebAssessment, paths: list[str]) -> dict[str, bool]:
    sent = run_guard(assessment, _SEND, [[ORIGIN + path, "GET"] for path in paths])
    return {path: DENIED_HOST not in url for path, url in zip(paths, sent)}


@pytest.mark.parametrize("path", EXCLUDED_SPELLINGS + AMBIGUOUS_PATHS)
def test_mirror_refuses_excluded_spellings_and_ambiguous_paths(path):
    assert not path_admitted(web(**EXCLUDING), path)


def test_guard_refuses_excluded_spellings_and_ambiguous_paths():
    paths = EXCLUDED_SPELLINGS + AMBIGUOUS_PATHS
    admitted = guard_admits(web(**EXCLUDING), paths)
    assert [path for path in paths if admitted[path]] == []
    assert guard_admits(web(**EXCLUDING), ["/", "/account", "/logoutx"]) == {
        "/": True,
        "/account": True,
        "/logoutx": True,
    }


@pytest.mark.parametrize(
    "path",
    ["/Logout", "/%6cogout", "/logout;jsessionid=ABC", "/account/%64elete"],
)
def test_admission_refuses_start_paths_that_spell_an_exclusion(path):
    with pytest.raises(ValueError, match="start paths"):
        web(**EXCLUDING, startPaths=[path])


def api_only(**overrides) -> WebAssessment:
    return web(
        **{
            "routes": [{"path": "/api", "methods": ["GET", "POST"]}],
            "exclusions": ["/api/admin"],
            "startPaths": ["/api"],
            **overrides,
        }
    )


def in_context(plan: dict, url: str) -> bool:
    (context,) = plan["env"]["contexts"]

    def matches(patterns: list[str]) -> bool:
        return any(
            re.fullmatch(re.sub(r"\\Q(.*?)\\E", lambda m: re.escape(m[1]), p), url)
            for p in patterns
        )

    return matches(context["includePaths"]) and not matches(context["excludePaths"])


#: Paths that resolve inside the route and outside the exclusion but are not
#: spelled that way. ZAP's context and its message export match URLs as
#: spelled, so the plan must not send them.
SPELLED_OUTSIDE_CONTEXT = ["/%61pi", "/api;v=1", "/%61pi/me", "/api/admin/%2e%2e/me"]


@pytest.mark.parametrize("path", SPELLED_OUTSIDE_CONTEXT)
def test_admission_refuses_plan_paths_spelled_outside_the_context(path):
    # The guard still lets such a request through when ZAP finds one.
    assert path_admitted(api_only(), path)
    plan = build_web_assessment_plan(api_only())
    assert not in_context(plan, ORIGIN + path)
    with pytest.raises(ValueError, match="start paths"):
        api_only(startPaths=[path])
    form = {**FORM, "verificationPath": "/api/me", "loginPath": "/api/login"}
    with pytest.raises(ValueError, match="identity verification"):
        api_only(identity={**form, "verificationPath": path})
    with pytest.raises(ValueError, match="form login"):
        api_only(identity={**form, "loginPath": path})
    graphql = {"format": "graphql", "inputArtifactRef": "art_graph"}
    with pytest.raises(ValueError, match="GraphQL endpoint"):
        api_only(mode="api", apiDefinition={**graphql, "endpointPath": path})


def test_every_path_the_plan_sends_is_in_its_context():
    assessment = api_only(
        startPaths=["/api", "/api/v1;x=1"],
        identity={**FORM, "verificationPath": "/api/me", "loginPath": "/api/login"},
    )
    plan = build_web_assessment_plan(assessment)
    (context,) = plan["env"]["contexts"]
    sent = [*context["urls"], context["authentication"]["parameters"]["loginPageUrl"]]
    sent += [r["url"] for job in jobs(plan, "requestor") for r in job["requests"]]
    assert sent and all(in_context(plan, url) for url in sent)


@pytest.mark.parametrize(
    "scope_name, path",
    [(name, path) for name, (_, cases) in ROUTE_SCOPES.items() for path in cases],
)
def test_mirror_compares_routes_canonically(scope_name, path):
    overrides, cases = ROUTE_SCOPES[scope_name]
    assert path_admitted(web(**overrides), path) is cases[path]


@pytest.mark.parametrize("scope_name", ROUTE_SCOPES)
def test_guard_compares_routes_canonically(scope_name):
    overrides, cases = ROUTE_SCOPES[scope_name]
    assert guard_admits(web(**overrides), list(cases)) == cases


def test_guard_and_mirror_share_one_canonical_form():
    from moonmind.schemas.repository_scanner_models import canonical_path

    paths = EXCLUDED_SPELLINGS + AMBIGUOUS_PATHS
    paths += [path for _, cases in ROUTE_SCOPES.values() for path in cases]
    driver = (
        "process.stdout.write(JSON.stringify("
        "JSON.parse(process.argv[1]).map((path) => canonical(path))));"
    )
    assert run_guard(web(), driver, paths) == [canonical_path(p) for p in paths]
    assert canonical_path("//Account/./%64elete;x=1") == "/Account/delete"
    assert canonical_path("/caf%c3%a9/") == "/caf%C3%A9"
    assert canonical_path("/x/..;/logout") == "/logout"
    assert canonical_path("/a%2Fb") is None


def test_identity_secret_is_a_placeholder_and_authentication_is_verified():
    plan = build_web_assessment_plan(web(identity=FORM))
    (context,) = plan["env"]["contexts"]
    (user,) = context["users"]
    assert user["credentials"]["password"] == "${" + SECRET_ENV + "}"
    assert context["authentication"]["verification"]["loggedInRegex"] == (
        r"\QSigned in as alice\E"
    )
    anonymous, as_identity = jobs(plan, "requestor")
    assert anonymous["requests"] == as_identity["requests"]
    assert anonymous["requests"][0]["url"] == f"{ORIGIN}/account"
    assert "user" not in anonymous.get("parameters", {})
    assert as_identity["parameters"]["user"] == "alice"
    assert all(j["parameters"]["user"] == "alice" for j in jobs(plan, "spider"))


def test_plan_durations_fit_inside_the_job_timeout():
    assessment = web(mode="active", activeStrength="low", timeoutSeconds=300)
    plan = build_web_assessment_plan(assessment)
    minutes = sum(
        job["parameters"].get("maxDuration", 0)
        + job["parameters"].get("maxScanDurationInMins", 0)
        for job in plan["jobs"]
    )
    assert minutes * 60 < build_web_assessment_job(assessment)["timeoutSeconds"]


# -- job --------------------------------------------------------------------


def test_job_runs_the_deployment_zap_image_through_scoped_egress():
    assessment = web(mode="api", apiDefinition=OPENAPI)
    job = ContainerJobSpec.model_validate(spec(assessment))
    assert job.image_source_ref == "web-assessment"
    assert job.network_mode == "bridge" and job.egress_policy_ref == "web-target"
    assert job.environment == [] and job.caches == []
    assert job.command[-3:] == ["/outputs/web-assessment", "-", "10"]
    assert "zap.sh -cmd -autorun" in job.command[1]
    (attachment,) = job.input_attachments
    assert (attachment.name, attachment.artifact_ref) == (
        "api-definition",
        "art_openapi",
    )
    assert [o.relative_path for o in job.outputs] == [
        "web-assessment/report.json",
        "web-assessment/messages.har",
    ]
    # Only active mode has a separate passive phase to keep.
    active = build_web_assessment_job(web(mode="active", activeStrength="low"))
    assert [o["name"] for o in active["outputs"]] == [
        "report",
        "messages",
        "passive-report",
        "passive-messages",
    ]
    # Secrets never travel in argv: the bearer argument names only the site.
    bearer = web(identity={**BEARER, "verificationPath": "/api"})
    command = build_web_assessment_job(bearer)["command"]
    # ZAP matches the header site against the request's host name only.
    assert command[-2] == "app.example.test"
    assert SECRET not in json.dumps(command)


def _launch_arguments(tmp_path, assessment: WebAssessment, **env) -> list[str]:
    """Run the rendered launch with a ``zap.sh`` that prints its arguments."""
    (tmp_path / "zap.sh").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    (tmp_path / "zap.sh").chmod(0o755)
    command = build_web_assessment_job(assessment)["command"]
    result = subprocess.run(
        ["sh", *command],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


@pytest.mark.parametrize("mode", ["baseline", "api", "active"])
def test_admitted_rate_limits_every_request_zap_sends(tmp_path, mode):
    overrides = {
        "baseline": {},
        "api": {"apiDefinition": OPENAPI},
        "active": {"activeStrength": "low"},
    }[mode]
    assessment = web(mode=mode, maxRequestsPerSecond=3, **overrides)
    argv = _launch_arguments(
        tmp_path, assessment, MOONMIND_EGRESS_PROXY="http://10.89.0.2:3128"
    )
    config = {argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-config"}
    # ZAP's network rate limiter throttles crawling, imports, verification and
    # attacks alike: one rule over every host at the admitted rate.
    rule = "network.ratelimit.rules.rule(0)."
    assert {
        rule + "enabled=true",
        rule + "regex=true",
        rule + "matchStr=.*",
        rule + "reqsPerSec=3",
        "network.connection.httpProxy.host=10.89.0.2",
    } <= config
    assert argv[:3] == ["-cmd", "-autorun", "/outputs/web-assessment/plan.yaml"]


@pytest.mark.parametrize(
    "override",
    [
        {"command": ["-c", "zap-full-scan.py -t http://app.example.test:8080"]},
        {"entrypoint": ["zap.sh"]},
        {"environment": [{"name": "MOONMIND_WEB_SECRET", "value": SECRET}]},
        {"networkMode": "none", "egressPolicyRef": None},
        {"caches": [{"cacheRef": "zap", "target": "/home/zap/.ZAP"}]},
        {"timeoutSeconds": 86400},
        {"inputAttachments": None},
        {"inputAttachments": [{"name": "x", "artifactRef": "art_other"}]},
        {"outputs": []},
        {"imageSourceRef": None, "image": "ghcr.io/zaproxy/zaproxy:stable"},
    ],
)
def test_job_rejects_content_its_admission_did_not_render(override):
    with pytest.raises(ValueError):
        ContainerJobSpec.model_validate(spec(web(), **override))


def test_web_assessment_is_its_own_workload():
    with pytest.raises(ValueError):
        ContainerJobSpec.model_validate(
            spec(
                web(),
                workloadProfile={"profileRef": "zap", "mode": "baseline"},
                imageSourceRef=None,
            )
        )
    with pytest.raises(ValueError):
        ContainerJobSpec.model_validate(
            spec(
                web(),
                imageAssessment={
                    "operation": "assess",
                    "target": "source",
                    "databaseCacheRef": "db",
                    "databaseDigest": "a" * 64,
                },
            )
        )


def _policy(destinations):
    return parse_egress_policies(
        json.dumps(
            [
                {
                    "policyRef": "web-target",
                    "allowedWorkflowIds": ["assessment"],
                    "allowedImageSourceRefs": ["web-assessment"],
                    "destinations": destinations,
                }
            ]
        )
    )


TARGET = {
    "host": "app.example.test",
    "purpose": "live-target",
    "protocol": "http",
    "port": 8080,
}


def test_web_egress_reaches_only_admitted_live_targets():
    assessment = web()
    (policy,) = _policy([TARGET])
    assert web_policy_admits(policy, assessment)
    for destinations in (
        [{**TARGET, "port": 443}],
        [{**TARGET, "protocol": "https"}],
        [{**TARGET, "host": "other.example.test"}],
        [TARGET, {**TARGET, "host": "api.github.com", "purpose": "provider-api"}],
    ):
        (policy,) = _policy(destinations)
        assert not web_policy_admits(policy, assessment)


def test_settings_admit_web_egress_only_for_its_target():
    def settings(destinations):
        return resolve_container_backend_settings(
            {
                IMAGE_SOURCES_ENV_KEY: json.dumps(
                    [
                        {
                            "sourceRef": "web-assessment",
                            "image": "ghcr.io/zaproxy/zaproxy:stable",
                        }
                    ]
                ),
                EGRESS_POLICIES_ENV_KEY: json.dumps(
                    [
                        {
                            "policyRef": "web-target",
                            "allowedWorkflowIds": ["assessment"],
                            "allowedImageSourceRefs": ["web-assessment"],
                            "destinations": destinations,
                        }
                    ]
                ),
            }
        )

    request = ContainerJobSubmitRequest(
        idempotencyKey="web",
        source={"source": "workflow", "workflowId": "assessment"},
        spec=spec(web()),
    )
    assert settings([TARGET]).authorize_egress(request).policy_ref == "web-target"
    with pytest.raises(ValueError, match="admitted targets"):
        settings([{**TARGET, "host": "other.example.test"}]).authorize_egress(request)


# -- scope and identity -----------------------------------------------------

from datetime import UTC, datetime, timedelta  # noqa: E402

from moonmind.schemas.container_job_models import (  # noqa: E402
    ContainerJobActivityRequest,
    OwnerIdentity,
    WorkloadCredentialAuthorization,
)
from moonmind.security.web_assessments import (  # noqa: E402
    WebEvidenceError,
    check_api_definition,
)
from moonmind.security.workload_credentials import (  # noqa: E402
    authorize_workload_credentials,
    launch_authorizations,
    web_identity_authorization,
)
from moonmind.security.workload_profiles import (  # noqa: E402
    AdmittedAssessmentScope,
    AssessmentTarget,
    resolved_job_within_scope,
    selection_within_scope,
)

NOW = datetime(2026, 10, 28, tzinfo=UTC)
GRANT = {
    "ref": "secret://web/alice",
    "purpose": "application_auth",
    "account": "alice",
    "profileRefs": ["web-assessment"],
    "expiresAt": (NOW + timedelta(hours=2)).isoformat(),
}


def scope(**overrides) -> AdmittedAssessmentScope:
    return AdmittedAssessmentScope.model_validate(
        {
            "assessmentRef": "web-1",
            "profileRefs": ["web-assessment"],
            "actionClasses": ["web-passive", "web-api"],
            "targets": [
                {
                    "webOrigin": ORIGIN,
                    "webRoutes": [
                        {"path": "/", "methods": ["GET"]},
                        {"path": "/login", "methods": ["GET", "POST"]},
                        {"path": "/api", "methods": ["GET", "POST"]},
                    ],
                    "webExclusions": ["/logout"],
                },
                {"artifactRef": "art_openapi"},
            ],
            "networkRefs": ["web-target"],
            "maxJobs": 4,
            "maxJobSeconds": 3600,
            "evidenceIntent": "web assessment",
            "grants": [GRANT],
            **overrides,
        }
    )


def scoped(**overrides) -> ContainerJobSpec:
    return ContainerJobSpec.model_validate(
        spec(web(assessmentRef="web-1", **overrides))
    )


def test_scope_targets_name_exactly_one_kind_with_routes_for_origins():
    with pytest.raises(ValueError):
        AssessmentTarget.model_validate({"webOrigin": ORIGIN})
    with pytest.raises(ValueError):
        AssessmentTarget.model_validate(
            {"workspacePath": ".", "webRoutes": [{"path": "/"}]}
        )
    with pytest.raises(ValueError):
        AssessmentTarget.model_validate(
            {"webOrigin": "http://localhost", "webRoutes": [{"path": "/"}]}
        )


def test_web_assessment_within_admitted_scope_is_accepted():
    job = scoped(mode="api", apiDefinition=OPENAPI)
    resolved_job_within_scope(job, scope(), ())
    assert selection_within_scope(job, scope())


@pytest.mark.parametrize(
    "overrides, scope_overrides, reason",
    [
        ({"mode": "active", "activeStrength": "low"}, {}, "action class"),
        ({"egressPolicyRef": "other-net"}, {}, "network"),
        ({"origin": "http://other.example.test:8080"}, {}, "origin"),
        (
            {"routes": [{"path": "/", "methods": ["GET", "DELETE"]}]},
            {},
            "route or method",
        ),
        ({"exclusions": []}, {}, "exclusion"),
        ({"timeoutSeconds": 3600}, {"maxJobSeconds": 900}, "timeout"),
        ({}, {"profileRefs": ["other"]}, "not admitted in this scope"),
        (
            {"mode": "api", "apiDefinition": {**OPENAPI, "inputArtifactRef": "art_x"}},
            {},
            "API definition",
        ),
    ],
)
def test_web_assessment_outside_scope_is_refused(overrides, scope_overrides, reason):
    job = scoped(**overrides)
    with pytest.raises(PermissionError, match=reason):
        resolved_job_within_scope(job, scope(**scope_overrides), ())
    assert not selection_within_scope(job, scope(**scope_overrides))


def test_scope_exclusions_bind_every_case_of_a_job_route():
    target = {
        "webOrigin": ORIGIN,
        "webRoutes": [{"path": "/api", "methods": ["GET"]}],
        "webExclusions": ["/API/internal"],
    }
    admitted = scope(targets=[target, {"artifactRef": "art_openapi"}])
    api_only = {"routes": [{"path": "/api"}], "startPaths": ["/api"]}
    # The scope's exclusion covers /api/internal in any case, so a job
    # testing /api must exclude it, in any case.
    with pytest.raises(PermissionError, match="exclusion"):
        resolved_job_within_scope(scoped(**api_only, exclusions=[]), admitted, ())
    resolved_job_within_scope(
        scoped(**api_only, exclusions=["/api/Internal"]), admitted, ()
    )


def test_web_assessment_for_another_assessment_is_refused():
    job = ContainerJobSpec.model_validate(spec(web(assessmentRef="web-2")))
    with pytest.raises(PermissionError, match="another assessment"):
        resolved_job_within_scope(job, scope(), ())


def test_identity_secret_needs_an_application_auth_grant_for_that_identity():
    job = scoped(identity=FORM)
    (decision,) = authorize_workload_credentials(
        job, scope(), (), principal="user:operator", now=NOW
    )
    assert decision["slot"] == "identity"
    assert decision["profileRef"] == "web-assessment"
    assert decision["account"] == "alice"
    assert SECRET not in json.dumps(decision, default=str)
    for grant, reason in (
        ({**GRANT, "account": "root"}, "identity"),
        ({**GRANT, "profileRefs": ["prowler"]}, "web assessment"),
        ({**GRANT, "expiresAt": (NOW + timedelta(minutes=5)).isoformat()}, "budget"),
        ({**GRANT, "ref": "secret://web/other"}, "not admitted"),
    ):
        with pytest.raises(PermissionError, match=reason):
            authorize_workload_credentials(
                job, scope(grants=[grant]), (), principal="user:operator", now=NOW
            )
    with pytest.raises(PermissionError, match="admitted assessment"):
        authorize_workload_credentials(
            job, None, (), principal="user:operator", now=NOW
        )
    assert (
        authorize_workload_credentials(
            scoped(), scope(), (), principal="user:operator", now=NOW
        )
        == []
    )


def _activity(job: ContainerJobSpec, decisions) -> ContainerJobActivityRequest:
    job_id = "container-job:" + "a" * 32
    return ContainerJobActivityRequest(
        jobId=job_id,
        owner=OwnerIdentity(principalType="user", principalId="operator"),
        ownershipToken=f"{job_id}:v1",
        request=ContainerJobSubmitRequest(
            idempotencyKey="web",
            source={"source": "workflow", "workflowId": "assessment"},
            spec=job.model_dump(by_alias=True, exclude_none=True),
        ),
        workloadCredentials=tuple(
            WorkloadCredentialAuthorization.model_validate({**item, "jobId": job_id})
            for item in decisions
        )
        or None,
    )


def test_worker_rechecks_the_identity_decision_before_delivery():
    job = scoped(identity=FORM)
    decisions = authorize_workload_credentials(
        job, scope(), (), principal="user:operator", now=NOW
    )
    request = _activity(job, decisions)
    assert web_identity_authorization(request, now=NOW).credential_ref == (
        "secret://web/alice"
    )
    # Profile slot delivery never handles the web identity.
    assert launch_authorizations(request, (), now=NOW) == []
    with pytest.raises(TimeoutError):
        web_identity_authorization(request, now=NOW + timedelta(hours=3))
    other = [{**decisions[0], "account": "root"}]
    with pytest.raises(PermissionError):
        web_identity_authorization(_activity(job, other), now=NOW)
    with pytest.raises(PermissionError):
        web_identity_authorization(_activity(job, []), now=NOW)
    with pytest.raises(PermissionError):
        web_identity_authorization(_activity(scoped(), decisions), now=NOW)


# -- API definitions --------------------------------------------------------


def _openapi(servers, paths):
    return json.dumps({"openapi": "3.0.3", "servers": servers, "paths": paths}).encode()


def test_api_definition_must_describe_only_admitted_routes():
    api = web(mode="api", apiDefinition=OPENAPI)
    get = {"get": {"responses": {}}}
    check_api_definition(api, _openapi([{"url": "/"}], {"/api/items": get}))
    check_api_definition(
        api, _openapi([{"url": ORIGIN + "/api"}], {"/items/{id}": get})
    )
    for body, code in (
        (
            _openapi([{"url": "http://other.example.test"}], {"/api": get}),
            "out_of_scope",
        ),
        (_openapi([{"url": "/"}], {"/search": {"post": {}}}), "out_of_scope"),
        (_openapi([{"url": "/"}], {"/api": {"delete": {}}}), "out_of_scope"),
        (_openapi([{"url": "/"}], {"/logout": get}), "out_of_scope"),
        (_openapi([{"url": "{scheme}://evil"}], {"/api": get}), "out_of_scope"),
        (b"openapi: 3.0.3", "malformed"),
        (_openapi([{"url": "/"}], {}), "malformed"),
    ):
        with pytest.raises(WebEvidenceError, match=code):
            check_api_definition(api, body)
    swagger = json.dumps(
        {"swagger": "2.0", "host": "evil.example.test", "paths": {"/api": get}}
    ).encode()
    with pytest.raises(WebEvidenceError, match="out_of_scope"):
        check_api_definition(api, swagger)


# -- evidence ---------------------------------------------------------------

from moonmind.security.web_assessments import (  # noqa: E402
    interpret_exit,
    sanitize_messages,
    sanitize_report,
    summarize_web_assessment,
)

LIMIT = 8 * 1024 * 1024


def alert(plugin, uri, method="GET", *, risk="1", param=""):
    # The traditional-json-plus shape ZAP 2.17 writes.
    return {
        "pluginid": plugin,
        "alert": f"rule {plugin}",
        "riskcode": risk,
        "confidence": "2",
        "instances": [
            {
                "uri": uri,
                "method": method,
                "param": param,
                "evidence": "<p>",
                "request-header": (
                    f"{method} {uri} HTTP/1.1\r\nAuthorization: Bearer {SECRET}\r\n"
                    f"Cookie: sid={SECRET}\r\n"
                ),
                "response-header": f"HTTP/1.1 200 OK\r\nSet-Cookie: sid={SECRET}\r\n",
                "response-body": f"echo {SECRET} " + "x" * 5000,
            }
        ],
    }


def report(*alerts, **extra) -> bytes:
    return json.dumps(
        {
            "@programName": "ZAP",
            "@version": "2.17.0",
            "site": [{"@name": ORIGIN, "alerts": list(alerts)}],
            "afPlanErrors": [],
            "afPlanWarns": [],
            **extra,
        }
    ).encode()


def entry(path, status=200, *, method="GET", origin=ORIGIN, text="", headers=()):
    return {
        "request": {
            "method": method,
            "url": origin + path,
            "headers": [
                {"name": "host", "value": "app.example.test"},
                {"name": "Cookie", "value": f"sid={SECRET}"},
            ],
            "cookies": [{"name": "sid", "value": SECRET}],
            "postData": (
                {
                    "mimeType": "application/x-www-form-urlencoded",
                    "text": f"username=alice&password={SECRET}",
                    "params": [{"name": "password", "value": SECRET}],
                }
                if method == "POST"
                else {"mimeType": "", "text": ""}
            ),
        },
        "response": {
            "status": status,
            "headers": [{"name": k, "value": v} for k, v in headers],
            "content": {"text": text},
        },
    }


def har(*entries) -> bytes:
    return json.dumps({"log": {"version": "1.2", "entries": list(entries)}}).encode()


EVERY_ROUTE = (entry("/"), entry("/login"), entry("/api/items"))


def summarize(assessment, *, exit_code=0, terminal="succeeded", **files):
    files = {
        key: (
            (sanitize_report if "report" in key else sanitize_messages)(
                value, [SECRET], LIMIT
            )
            if value is not None
            else None
        )
        for key, value in files.items()
    }
    return summarize_web_assessment(
        assessment,
        report=files.get("report"),
        messages=files.get("messages"),
        passive_report=files.get("passive_report"),
        passive_messages=files.get("passive_messages"),
        exit_code=exit_code,
        terminal_state=terminal,
        native_ref="art_report",
        messages_ref="art_messages",
        plan_ref="art_plan",
    )


def test_exit_codes_separate_plan_outcomes_from_job_failure():
    assert interpret_exit(0, "succeeded").plan == "completed"
    # ZAP reports plan errors and warnings with exit codes 1 and 2; the
    # container itself finished.
    for code, plan in ((1, "errors"), (2, "warnings")):
        execution = interpret_exit(code, "failed")
        assert (execution.state, execution.plan) == ("succeeded", plan)
    for code in (126, 137, None):
        execution = interpret_exit(code, "failed")
        assert (execution.state, execution.plan) == ("failed", "not_completed")
    for terminal in ("timed_out", "canceled"):
        execution = interpret_exit(0, terminal)
        assert (execution.state, execution.plan) == (terminal, "not_completed")


def test_complete_baseline_attributes_findings_and_redacts_secrets():
    summary = summarize(
        web(),
        report=report(alert("10021", f"{ORIGIN}/"), alert("10038", f"{ORIGIN}/login")),
        messages=har(*EVERY_ROUTE),
    )
    assert summary.status == "complete" and summary.limitations == []
    assert summary.execution.version == "2.17.0"
    assert summary.coverage.tested_routes == ["GET /", "GET /api/items", "GET /login"]
    assert summary.coverage.passive_checks and not summary.coverage.active_checks
    first = summary.findings[0]
    assert (first.rule_id, first.route, first.method, first.identity, first.phase) == (
        "10021",
        "/",
        "GET",
        "anonymous",
        "passive",
    )
    assert first.target == ORIGIN
    assert first.reproduction.startswith("art_report#alert/10021/")
    assert {f.finding_id for f in summary.result.findings} == {
        f.finding_id for f in summary.findings
    }
    # Findings are evidence only and go to review Skills.
    assert summary.target_actions == "none"
    assert summary.review_skills == ["security-investigate", "security-remediate"]
    text = summary.model_dump_json(by_alias=True)
    assert SECRET not in text
    assert len(first.response_excerpt.encode()) <= 1024


def test_sanitizers_remove_credentials_sessions_and_login_bodies():
    raw = har(entry("/login", 302, method="POST"), entry("/account", text=SECRET))
    safe = sanitize_messages(raw, [SECRET], LIMIT)
    assert SECRET.encode() not in safe
    login = json.loads(safe)["log"]["entries"][0]["request"]
    assert login["postData"]["text"] == "[REDACTED]"
    assert {h["value"] for h in login["headers"] if h["name"] == "Cookie"} == {
        "[REDACTED]"
    }
    native = sanitize_report(report(alert("1", f"{ORIGIN}/")), [SECRET], LIMIT)
    assert SECRET.encode() not in native
    instance = json.loads(native)["site"][0]["alerts"][0]["instances"][0]
    assert "Authorization: [REDACTED]" in instance["request-header"]
    assert "Set-Cookie: [REDACTED]" in instance["response-header"]


def test_denied_redirects_and_unreachable_routes_cannot_report_clean():
    summary = summarize(
        web(),
        report=report(),
        messages=har(
            *EVERY_ROUTE,
            entry("/away", 302, headers=[("Location", "http://outside.example.test/")]),
            entry("/gone", 502),
            entry("/", origin="http://outside.example.test", status=403),
        ),
    )
    assert summary.status == "partial"
    assert "out_of_scope_requests_denied" in summary.limitations
    assert "routes_unreachable" in summary.limitations
    assert "redirect GET /away -> http://outside.example.test/" in (
        summary.coverage.denied_requests
    )
    assert (
        "off-origin GET http://outside.example.test" in summary.coverage.denied_requests
    )
    assert summary.coverage.unreachable_routes == ["GET /gone"]


def test_incomplete_crawl_is_partial_with_the_untested_routes():
    summary = summarize(web(), report=report(), messages=har(entry("/")))
    assert summary.status == "partial"
    assert summary.coverage.untested_routes == ["/login", "/api"]
    assert "admitted_routes_untested" in summary.limitations
    nothing = summarize(web(), report=report(), messages=har())
    assert {"no_routes_tested", "admitted_routes_untested"} <= set(nothing.limitations)


@pytest.mark.parametrize(
    "files, limitation",
    [
        ({"report": b"{not json", "messages": har(*EVERY_ROUTE)}, "report_malformed"),
        ({"report": report(), "messages": None}, "messages_unavailable"),
        ({"report": None, "messages": har(*EVERY_ROUTE)}, "final_report_unavailable"),
    ],
)
def test_missing_or_malformed_output_is_partial(files, limitation):
    if files["report"] == b"{not json":
        summary = summarize_web_assessment(
            web(),
            report=files["report"],
            messages=sanitize_messages(files["messages"], [], LIMIT),
            passive_report=None,
            passive_messages=None,
            exit_code=0,
            terminal_state="succeeded",
        )
    else:
        summary = summarize(web(), **files)
    assert summary.status == "partial" and limitation in summary.limitations


@pytest.mark.parametrize(
    "sanitize, body",
    [
        (sanitize_report, {"site": [None]}),
        (sanitize_report, {"site": [{"alerts": [{"instances": [1]}]}]}),
        (sanitize_report, {"site": [{"alerts": "none"}]}),
        (sanitize_messages, {"log": []}),
        (sanitize_messages, {"log": {"entries": [None]}}),
        (sanitize_messages, {"log": {"entries": [{"request": []}]}}),
        (sanitize_messages, {"log": {"entries": [{"request": {"headers": [0]}}]}}),
        (
            sanitize_messages,
            {"log": {"entries": [{"request": {"postData": {"params": [None]}}}]}},
        ),
        (sanitize_messages, {"log": {"entries": [{"response": {"content": "x"}}]}}),
    ],
)
def test_malformed_nested_evidence_is_a_bounded_diagnostic(sanitize, body):
    with pytest.raises(WebEvidenceError, match="_malformed$"):
        sanitize(json.dumps(body).encode(), [SECRET], LIMIT)


def test_plan_errors_warnings_and_early_stops_are_partial():
    for extra, limitation in (
        ({"afPlanErrors": ["spider failed"]}, "zap_plan_errors"),
        ({"afPlanWarns": ["no urls"]}, "zap_plan_warnings"),
        (
            {"stoppingInsight": {"key": "insight.auth.failure"}},
            "zap_stopped:insight.auth.failure",
        ),
    ):
        summary = summarize(web(), report=report(**extra), messages=har(*EVERY_ROUTE))
        assert limitation in summary.limitations and summary.status == "partial"
    warned = summarize(web(), exit_code=2, report=report(), messages=har(*EVERY_ROUTE))
    assert warned.execution.plan == "warnings" and warned.status == "partial"


def test_active_findings_are_separated_from_the_passive_phase():
    assessment = web(mode="active", activeStrength="low")
    passive = report(alert("10021", f"{ORIGIN}/"))
    summary = summarize(
        assessment,
        passive_report=passive,
        passive_messages=har(*EVERY_ROUTE),
        report=report(
            alert("10021", f"{ORIGIN}/"),
            alert("40012", f"{ORIGIN}/api/items", risk="3", param="name"),
        ),
        messages=har(*EVERY_ROUTE),
    )
    assert summary.status == "complete" and summary.coverage.active_checks
    phases = {(f.rule_id, f.phase) for f in summary.findings}
    assert phases == {("10021", "passive"), ("40012", "active")}


def test_timeout_during_active_testing_keeps_the_passive_phase():
    summary = summarize(
        web(mode="active", activeStrength="medium"),
        terminal="timed_out",
        exit_code=None,
        passive_report=report(alert("10021", f"{ORIGIN}/")),
        passive_messages=har(*EVERY_ROUTE),
    )
    assert summary.status == "partial"
    assert summary.execution.state == "timed_out"
    assert {"container_job_timed_out", "final_report_unavailable"} <= set(
        summary.limitations
    )
    assert not summary.coverage.active_checks and summary.coverage.passive_checks
    assert [f.phase for f in summary.findings] == ["passive"]
    assert summary.coverage.tested_routes


def _identity_run(*responses, identity=FORM, challenge=None):
    verify = [
        entry("/account", status, text=text, headers=headers)
        for status, text, headers in responses
    ]
    if challenge:
        verify.append(
            entry("/api/items", 401, headers=[("WWW-Authenticate", challenge)])
        )
    return summarize(
        web(identity=identity),
        report=report(),
        messages=har(*verify, *EVERY_ROUTE),
    )


ANON = (302, "", [("Location", "/login")])
SIGNED_IN = (200, "<p>Signed in as alice</p>", [])


def test_authentication_is_verified_against_anonymous_access():
    summary = _identity_run(ANON, (302, "", []), SIGNED_IN, SIGNED_IN)
    auth = summary.coverage.authentication
    assert (auth.status, auth.anonymous_compared) == ("verified", True)
    assert summary.status == "complete"
    assert all(f.identity == "alice" for f in summary.findings)


@pytest.mark.parametrize(
    "responses, reason",
    [
        ((ANON, ANON), "did not answer for the identity"),
        ((SIGNED_IN, SIGNED_IN), "also answers anonymously"),
        ((ANON, SIGNED_IN, ANON), "session expired"),
        ((ANON,), "not requested"),
    ],
)
def test_failed_or_unproven_authentication_is_partial_with_a_reason(responses, reason):
    summary = _identity_run(*responses)
    auth = summary.coverage.authentication
    assert auth.status in {"failed", "not_attempted"} and reason in auth.reason
    assert summary.status == "partial"


def test_session_lost_during_active_testing_is_partial():
    signed_in = entry("/account", 200, text="<p>Signed in as alice</p>")
    passive = har(entry("/account", 302), signed_in, *EVERY_ROUTE)
    # Attacks on the route change its query and do not check the session.
    attacked = entry("/account?q=%3Cscript%3E", 500)
    expired = entry("/account", 302, headers=[("Location", "/login")])

    def run(*active):
        return summarize(
            web(mode="active", activeStrength="low", identity=FORM),
            passive_report=report(),
            passive_messages=passive,
            report=report(),
            messages=har(
                entry("/account", 302), signed_in, *EVERY_ROUTE, signed_in, *active
            ),
        )

    kept = run(attacked, signed_in)
    assert kept.coverage.authentication.status == "verified"
    assert kept.status == "complete"
    lost = run(signed_in, expired)
    auth = lost.coverage.authentication
    assert (auth.status, auth.anonymous_compared) == ("failed", True)
    assert "session expired" in auth.reason
    assert lost.status == "partial" and "authentication_failed" in lost.limitations


PUBLIC = (200, "<p>Signed out</p>", [])
SIGNED_IN_SVC = (200, "<p>Signed in as svc</p>", [])
REJECTED = (401, "", [("WWW-Authenticate", "Bearer")])


def test_bearer_identity_is_verified_only_by_its_marker():
    summary = _identity_run(SIGNED_IN_SVC, SIGNED_IN_SVC, identity=BEARER)
    auth = summary.coverage.authentication
    # The bearer header is on every request, so there is no anonymous one.
    assert (auth.method, auth.status, auth.anonymous_compared) == (
        "bearer",
        "verified",
        False,
    )
    assert summary.status == "complete"
    assert all(f.identity == "svc" for f in summary.findings)


@pytest.mark.parametrize(
    "responses, reason",
    [
        # A verification route answering everyone proves nothing.
        ((PUBLIC, PUBLIC), "did not answer for the identity"),
        # An invalid or expired token.
        ((REJECTED, REJECTED), "did not answer for the identity"),
        ((SIGNED_IN_SVC, SIGNED_IN_SVC, REJECTED), "session expired"),
    ],
)
def test_unproven_bearer_authentication_is_partial(responses, reason):
    summary = _identity_run(*responses, identity=BEARER)
    auth = summary.coverage.authentication
    assert auth.status == "failed" and reason in auth.reason
    assert not auth.anonymous_compared
    assert summary.status == "partial"
    assert "authentication_failed" in summary.limitations


def test_unsupported_login_challenges_and_inaccessible_routes_are_explicit():
    summary = _identity_run(ANON, SIGNED_IN, challenge="Negotiate")
    auth = summary.coverage.authentication
    assert auth.status == "unsupported" and "negotiate" in auth.reason
    assert summary.coverage.inaccessible_routes == ["GET /api/items"]
    assert {"authentication_unsupported", "routes_inaccessible"} <= set(
        summary.limitations
    )


def test_unsent_site_tree_nodes_are_not_unreachable_or_failed_logins():
    # ZAP exports folder nodes and unsent placeholders with status 0.
    summary = _identity_run(ANON, SIGNED_IN, SIGNED_IN, (0, "", []))
    assert summary.coverage.authentication.status == "verified"
    folder = summarize(
        web(),
        report=report(),
        messages=har(*EVERY_ROUTE, entry("/api", 0), entry("/api/items/7", 200)),
    )
    assert folder.coverage.unreachable_routes == []
    assert folder.status == "complete"


from moonmind.security.assessments import (  # noqa: E402
    AssessmentRequest,
    compare_observations,
)
from moonmind.workflows.skills.security_assessment import _web_observation  # noqa: E402

NOW = datetime(2026, 10, 28, tzinfo=UTC)


def _observe(*paths, findings=()):
    summary = summarize(
        web(routes=[{"path": "/", "methods": ["GET"]}]),
        report=report(*findings),
        messages=har(*(entry(path) for path in paths)),
    )
    assert summary.status == "complete"
    request = AssessmentRequest(
        scope={"assets": [ORIGIN]},
        tools=["retained-report"],
        reportRefs=["art_summary"],
        credentialRefs=[],
        networkRefs=[],
        budget={"baseSeconds": 60, "maxSeconds": 120, "progressStallSeconds": 60},
    )
    return _web_observation(request, summary, "art_summary", NOW)


@pytest.mark.parametrize(
    "rescanned, state",
    [(("/public",), "not_reassessed"), (("/admin", "/public"), "absent_comparable")],
)
def test_web_absence_is_comparable_only_over_the_same_tested_routes(rescanned, state):
    baseline = compare_observations(
        _observe("/admin", "/public", findings=[alert("10021", f"{ORIGIN}/admin")]),
        None,
        now=NOW,
    )
    result = compare_observations(_observe(*rescanned), baseline, now=NOW)
    assert [row["state"] for row in result["findings"]] == [state]
