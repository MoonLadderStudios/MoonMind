"""A process HOME check keeps its cause from the Omnigent answer to admission.

Every case drives the real client through a recording transport, so the
requests sent, the error class and the operator guidance are all observed.
"""

from __future__ import annotations

import copy

import httpx
import pytest

from moonmind.omnigent.harness_platform.materializers import (
    ProcessHomeDenied,
    ProcessHomeUnsupported,
    ProcessHomeUnverified,
    ProviderConfigurationHandoffUnavailable,
    snapshot_provider_configuration,
)
from moonmind.workflows.adapters import omnigent_client
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from tests.unit.omnigent.test_claude_process_home import profile_with_process_home
from tests.unit.omnigent.test_oauth_private_configuration import claude_oauth_profile

_TOKEN = "omnigent-bearer-for-process-home-check"
_PRINCIPAL = "moonmind-service"
_SHARED = {"session_process_home": True, "single_user": False}
_ADMIN = {"user_id": "operator", "is_admin": True}


class _Recorder:
    """Answer scripted replies in order and record every request."""

    def __init__(self, replies: dict[str, list]) -> None:
        self._replies = {path: list(answers) for path, answers in replies.items()}
        self.requests: list[tuple[str, str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(
            (request.method, path, request.headers.get("authorization", ""))
        )
        reply = self._replies[path].pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    @property
    def paths(self) -> list[str]:
        return [path for _method, path, _auth in self.requests]


def _client(recorder: _Recorder, **kwargs) -> OmnigentHttpClient:
    return OmnigentHttpClient(
        base_url="http://omnigent.test",
        api_token=_TOKEN,
        transport=httpx.MockTransport(recorder),
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,machine,outcome,paths",
    [
        (
            {"/v1/info": [{"session_process_home": True, "single_user": True}]},
            False,
            "supported",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [{"session_process_home": True, "single_user": True}]},
            True,
            "supported",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [_SHARED], "/v1/me": [_ADMIN]},
            False,
            "supported",
            ["/v1/info", "/v1/me"],
        ),
        # Omnigent issues no machine token to an administrator, and refuses
        # the identity endpoint to one, so the answer needs no /v1/me.
        ({"/v1/info": [_SHARED]}, True, "denied", ["/v1/info"]),
        (
            {
                "/v1/info": [_SHARED],
                "/v1/me": [{"user_id": "viewer", "is_admin": False}],
            },
            False,
            "denied",
            ["/v1/info", "/v1/me"],
        ),
        ({"/v1/info": [{}]}, False, "unsupported", ["/v1/info"]),
        (
            {"/v1/info": [{"session_process_home": False}]},
            True,
            "unsupported",
            ["/v1/info"],
        ),
        # A malformed answer cannot prove or refuse the capability.
        (
            {"/v1/info": [httpx.Response(200, text="<html>proxy</html>")]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [httpx.Response(200, content=b"")]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [[{"session_process_home": True}]]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [{"session_process_home": "true"}]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [{"session_process_home": True, "single_user": "yes"}]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        (
            {"/v1/info": [httpx.Response(503, json={"detail": "starting"})]},
            False,
            "unverified",
            ["/v1/info"],
        ),
        ({"/v1/info": [httpx.ReadTimeout("slow")]}, False, "unverified", ["/v1/info"]),
        # A failed identity check is not a denial.
        (
            {
                "/v1/info": [_SHARED],
                "/v1/me": [httpx.Response(401, json={"detail": "Not authenticated"})],
            },
            False,
            "unverified",
            ["/v1/info", "/v1/me"],
        ),
        (
            {"/v1/info": [_SHARED], "/v1/me": [{"user_id": "operator"}]},
            False,
            "unverified",
            ["/v1/info", "/v1/me"],
        ),
        (
            {"/v1/info": [_SHARED], "/v1/me": [httpx.ReadTimeout("slow")]},
            False,
            "unverified",
            ["/v1/info", "/v1/me"],
        ),
    ],
    ids=[
        "single-user",
        "single-user-machine",
        "shared-admin",
        "shared-machine",
        "shared-non-admin",
        "absent-capability",
        "false-capability",
        "non-json-info",
        "empty-info",
        "non-object-info",
        "string-capability",
        "string-single-user",
        "info-http-error",
        "info-timeout",
        "identity-unauthenticated",
        "identity-without-admin-flag",
        "identity-timeout",
    ],
)
async def test_check_keeps_the_cause(replies, machine, outcome, paths) -> None:
    recorder = _Recorder(replies)
    client = _client(recorder, **({"machine_principal": _PRINCIPAL} if machine else {}))

    check = await client.check_session_process_home()

    assert check.outcome == outcome
    assert recorder.paths == paths
    assert {auth for _method, _path, auth in recorder.requests} == {f"Bearer {_TOKEN}"}
    assert all(method == "GET" for method, _path, _auth in recorder.requests)
    assert bool(check.detail) == (outcome == "unverified")
    assert _TOKEN not in check.detail


@pytest.mark.asyncio
async def test_unverified_detail_names_the_request_without_the_credential() -> None:
    # A proxy that echoes the request must not carry the bearer into diagnostics.
    recorder = _Recorder({"/v1/info": [httpx.ConnectError(f"refused Bearer {_TOKEN}")]})

    check = await _client(recorder).check_session_process_home()

    assert check.outcome == "unverified"
    assert check.detail.startswith("GET /v1/info failed: Omnigent transport error")
    assert _TOKEN not in check.detail


@pytest.fixture
def omnigent(monkeypatch):
    """Route the admission gate's own client through a recording transport."""

    monkeypatch.setenv("OMNIGENT_SERVER_URL", "http://omnigent.test")
    monkeypatch.setenv("OMNIGENT_API_TOKEN", _TOKEN)
    monkeypatch.delenv("OMNIGENT_MACHINE_SUB", raising=False)
    holder: dict[str, _Recorder] = {}

    def serve(replies: dict[str, list], *, machine: bool = False) -> _Recorder:
        if machine:
            from moonmind.omnigent import settings

            monkeypatch.delenv("OMNIGENT_API_TOKEN")
            monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")
            monkeypatch.setenv("OMNIGENT_MACHINE_SUB", _PRINCIPAL)
            # The real token source asks Omnigent's grant endpoint; the pinned
            # gate in test_machine_token_paths covers that credential.
            monkeypatch.setattr(settings, "resolved_api_token", lambda: _TOKEN)
        holder["recorder"] = _Recorder(replies)
        pool = httpx.AsyncClient(transport=httpx.MockTransport(holder["recorder"]))
        monkeypatch.setattr(omnigent_client, "shared_pool_client", lambda: pool)
        return holder["recorder"]

    return serve


async def _admit(configuration):
    from api_service.services.omnigent_execution_plan_service import (
        _require_process_home_server,
    )

    await _require_process_home_server({"primary-model": configuration})


def _home_configuration():
    return snapshot_provider_configuration(profile_with_process_home())


_PROFILE_ADVICE = "a Provider Profile without a process HOME"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,machine",
    [
        ({"/v1/info": [{"session_process_home": True, "single_user": True}]}, False),
        ({"/v1/info": [_SHARED], "/v1/me": [_ADMIN]}, False),
    ],
    ids=["single-user", "shared-admin"],
)
async def test_admission_accepts_a_confirmed_process_home(
    omnigent, replies, machine
) -> None:
    recorder = omnigent(replies, machine=machine)
    configuration = _home_configuration()
    selected = copy.deepcopy(configuration)

    await _admit(configuration)

    assert recorder.paths == list(replies)
    assert configuration == selected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,machine,error,guidance",
    [
        (
            {"/v1/info": [{"session_process_home": False}]},
            False,
            ProcessHomeUnsupported,
            "does not offer a session process HOME",
        ),
        (
            {"/v1/info": [_SHARED]},
            True,
            ProcessHomeDenied,
            f"machine principal {_PRINCIPAL!r}",
        ),
        (
            {
                "/v1/info": [_SHARED],
                "/v1/me": [{"user_id": "viewer", "is_admin": False}],
            },
            False,
            ProcessHomeDenied,
            "the credential MoonMind calls it with is not an administrator's",
        ),
    ],
    ids=["unsupported", "machine-denied", "token-denied"],
)
async def test_confirmed_refusal_names_its_cause(
    omnigent, replies, machine, error, guidance
) -> None:
    recorder = omnigent(replies, machine=machine)
    configuration = _home_configuration()
    selected = copy.deepcopy(configuration)

    with pytest.raises(error) as refused:
        await _admit(configuration)

    # Only a confirmed refusal lets new native work keep its own route.
    assert isinstance(refused.value, ProviderConfigurationHandoffUnavailable)
    assert (
        refused.value.code
        == {
            ProcessHomeUnsupported: "omnigent_process_home_unsupported",
            ProcessHomeDenied: "omnigent_process_home_denied",
        }[error]
    )
    message = str(refused.value)
    assert guidance in message
    assert _PROFILE_ADVICE in message
    assert _TOKEN not in message
    assert recorder.paths == list(replies)
    assert configuration == selected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,machine,cause",
    [
        (
            {"/v1/info": [httpx.ConnectError(f"refused Bearer {_TOKEN}")]},
            False,
            "GET /v1/info failed",
        ),
        ({"/v1/info": [httpx.ConnectError("refused")]}, True, "GET /v1/info failed"),
        ({"/v1/info": [httpx.ReadTimeout("slow")]}, False, "GET /v1/info failed"),
        (
            {"/v1/info": [httpx.Response(200, text="not json")]},
            True,
            "did not answer with a JSON object",
        ),
        (
            {
                "/v1/info": [_SHARED],
                "/v1/me": [httpx.Response(401, json={"detail": "Not authenticated"})],
            },
            False,
            "GET /v1/me failed: Omnigent HTTP 401",
        ),
    ],
    ids=[
        "unreachable",
        "unreachable-machine",
        "timeout",
        "malformed-info",
        "identity-failed",
    ],
)
async def test_unverified_check_admits_nothing_and_suggests_no_other_profile(
    omnigent, monkeypatch, replies, machine, cause
) -> None:
    from api_service.services import omnigent_execution_plan_service as plans

    # Keep the connect grace short; recovery inside it is tested below.
    monkeypatch.setattr(plans, "_PROCESS_HOME_CHECK_OUTAGE_GRACE_SECONDS", 0.0)
    recorder = omnigent(replies, machine=machine)
    configuration = _home_configuration()
    selected = copy.deepcopy(configuration)

    with pytest.raises(ProcessHomeUnverified) as refused:
        await _admit(configuration)

    # Not a handoff refusal, so pool preparation picks no native route and
    # re-admission no recorded plan; the API answers it as retryable.
    assert not isinstance(refused.value, ValueError)
    assert refused.value.code == "omnigent_process_home_unverified"
    message = str(refused.value)
    assert cause in message
    assert "retry" in message
    assert "Provider Profile without" not in message
    assert "machine principal" not in message
    assert _TOKEN not in message
    assert recorder.paths == list(replies)
    assert configuration == selected


@pytest.mark.asyncio
async def test_admission_recovers_after_a_timeout(omnigent) -> None:
    recorder = omnigent(
        {"/v1/info": [httpx.ReadTimeout("slow"), _SHARED], "/v1/me": [_ADMIN]}
    )
    configuration = _home_configuration()

    with pytest.raises(ProcessHomeUnverified):
        await _admit(configuration)
    await _admit(configuration)

    assert recorder.paths == ["/v1/info", "/v1/info", "/v1/me"]


@pytest.mark.asyncio
async def test_admission_rides_out_a_brief_restart(omnigent, monkeypatch) -> None:
    monkeypatch.setattr(omnigent_client, "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS", 0.01)
    recorder = omnigent(
        {
            "/v1/info": [
                httpx.ConnectError("refused"),
                httpx.ConnectError("refused"),
                _SHARED,
            ],
            "/v1/me": [_ADMIN],
        }
    )

    await _admit(_home_configuration())

    assert recorder.paths == ["/v1/info", "/v1/info", "/v1/info", "/v1/me"]


@pytest.mark.asyncio
async def test_configurations_without_a_process_home_send_no_check(omnigent) -> None:
    from moonmind.omnigent.credential_materializers import _claude_process_home
    from moonmind.omnigent.harness_platform.materializers import (
        claude_provider_config_endpoint,
    )
    from tests.unit.omnigent.test_claude_api_key_provider_config import _api_key_profile
    from tests.unit.omnigent.test_claude_profile_configuration import configuration

    recorder = omnigent({})
    await _admit(snapshot_provider_configuration(claude_oauth_profile()))
    config = configuration()
    endpoint, reason = claude_provider_config_endpoint(
        _api_key_profile(
            home_path_overrides=config["homePathOverrides"],
            file_templates=config["fileTemplates"],
        )
    )
    assert endpoint is not None, reason
    assert _claude_process_home(endpoint) is None
    await _admit(endpoint)

    assert recorder.requests == []
