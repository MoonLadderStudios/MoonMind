from __future__ import annotations

import json
import time

import pytest

from moonmind.config.settings import AppSettings, SecuritySettings
from moonmind.security.outbound_scan import (
    OutboundBundleItem,
    OutboundFinding,
    OutboundScanResult,
    resolve_high_security_mode,
    scan_outbound_bundle,
    scan_outbound_text,
)


def test_high_security_mode_settings_and_precedence(monkeypatch) -> None:
    monkeypatch.setenv("MOONMIND_HIGH_SECURITY_MODE", "true")

    security_settings = SecuritySettings()
    app_settings = AppSettings(security=security_settings)

    assert security_settings.high_security_mode is True
    assert resolve_high_security_mode(settings=app_settings) is True
    assert resolve_high_security_mode(settings=security_settings) is True
    assert resolve_high_security_mode(True, settings=SecuritySettings()) is True


def test_high_security_mode_explicit_false_cannot_downgrade_operator_true(
    monkeypatch,
) -> None:
    """MoonMind#809: an untrusted explicit=False must not disable operator policy."""

    monkeypatch.setenv("MOONMIND_HIGH_SECURITY_MODE", "true")
    security_settings = SecuritySettings()
    app_settings = AppSettings(security=security_settings)
    assert security_settings.high_security_mode is True

    # Explicit False defers to the operator-required True instead of disabling.
    assert resolve_high_security_mode(False, settings=app_settings) is True
    assert resolve_high_security_mode(False) is True

    scan_result = scan_outbound_text(
        "password=synthetic-secret-value",
        location="comment.body",
        high_security_mode=False,
    )
    assert scan_result.allowed is False
    assert scan_result.decision == "block"


def test_high_security_mode_explicit_true_opts_in_when_operator_false(
    monkeypatch,
) -> None:
    monkeypatch.setenv("MOONMIND_HIGH_SECURITY_MODE", "false")

    assert resolve_high_security_mode(True) is True
    assert resolve_high_security_mode(False) is False
    assert resolve_high_security_mode(None) is False

    clean = scan_outbound_text(
        "hello world",
        location="comment.body",
        high_security_mode=True,
    )
    assert clean.allowed is True


def test_scan_result_and_finding_serialize_with_stable_aliases() -> None:
    finding = OutboundFinding(
        category="credential",
        location="comment.body",
        redacted_preview="password=[REDACTED]",
    )
    result = OutboundScanResult(
        allowed=False,
        decision="block",
        high_security_mode=True,
        findings=[finding],
        sanitized_diagnostics=["Blocked outbound content: credential at comment.body"],
    )

    dumped = result.model_dump(by_alias=True)

    assert dumped["highSecurityMode"] is True
    assert dumped["findings"][0]["redactedPreview"] == "password=[REDACTED]"
    assert dumped["sanitizedDiagnostics"] == [
        "Blocked outbound content: credential at comment.body"
    ]


def test_high_security_text_scan_blocks_with_redacted_diagnostics() -> None:
    raw_secret = "not-a-real-secret-value"
    result = scan_outbound_text(
        f"please post password={raw_secret}",
        location="comment.body",
        high_security_mode=True,
    )

    dumped = str(result.model_dump())

    assert result.allowed is False
    assert result.decision == "block"
    assert result.findings[0].category == "credential"
    assert result.findings[0].location == "comment.body"
    assert raw_secret not in dumped
    assert "password=[REDACTED]" in dumped


def test_high_security_text_scan_blocks_quoted_secret_assignments() -> None:
    double_quoted_secret = "quoted-secret-value"
    single_quoted_secret = "single-quoted-secret"

    result = scan_outbound_text(
        f'api_key="{double_quoted_secret}"\npassword: \'{single_quoted_secret}\'',
        location="config.payload",
        high_security_mode=True,
    )

    dumped = str(result.model_dump())

    assert result.allowed is False
    assert result.decision == "block"
    assert [finding.category for finding in result.findings] == [
        "credential",
        "credential",
    ]
    assert double_quoted_secret not in dumped
    assert single_quoted_secret not in dumped


def test_high_security_bundle_scan_blocks_with_item_location() -> None:
    raw_secret = "bundle-secret-value"
    result = scan_outbound_bundle(
        [
            OutboundBundleItem(location="commit.message", content="normal message"),
            {
                "location": "diff:service.py",
                "content": f"api_key={raw_secret}",
            },
        ],
        high_security_mode=True,
    )

    dumped = str(result.model_dump())

    assert result.allowed is False
    assert result.decision == "block"
    assert [(finding.category, finding.location) for finding in result.findings] == [
        ("credential", "diff:service.py")
    ]
    assert raw_secret not in dumped
    assert "api_key=[REDACTED]" in dumped


def test_disabled_mode_allows_and_preserves_original_content() -> None:
    text = "message contains password=left-unchanged"
    bundle = [
        OutboundBundleItem(location="commit.message", content=text),
        OutboundBundleItem(location="diff:app.py", content="token=left-unchanged"),
    ]

    text_result = scan_outbound_text(
        text,
        location="message.body",
        high_security_mode=False,
    )
    bundle_result = scan_outbound_bundle(bundle, high_security_mode=False)

    assert text_result.allowed is True
    assert text_result.decision == "allow"
    assert text_result.findings == []
    assert text_result.original_content == text
    assert bundle_result.allowed is True
    assert bundle_result.findings == []
    assert bundle_result.original_bundle == bundle


def test_push_scan_coverage_error_fails_closed_on_truncation() -> None:
    from moonmind.security.outbound_scan import push_scan_coverage_error

    assert (
        push_scan_coverage_error(
            commit_range="origin/main..feature",
            commit_metadata_len=10,
            max_commit_metadata_chars=100_000,
            changed_file_count=5,
            max_changed_files=200,
        )
        is None
    )

    metadata_reason = push_scan_coverage_error(
        commit_range="origin/main..feature",
        commit_metadata_len=100_001,
        max_commit_metadata_chars=100_000,
        changed_file_count=1,
        max_changed_files=200,
    )
    assert metadata_reason is not None
    assert "coverage incomplete" in metadata_reason
    assert "origin/main..feature" in metadata_reason

    files_reason = push_scan_coverage_error(
        commit_range="origin/main..feature",
        commit_metadata_len=10,
        max_commit_metadata_chars=100_000,
        changed_file_count=201,
        max_changed_files=200,
    )
    assert files_reason is not None
    assert "changed file list" in files_reason

    diff_reason = push_scan_coverage_error(
        commit_range="origin/main..feature",
        commit_metadata_len=10,
        max_commit_metadata_chars=100_000,
        changed_file_count=1,
        max_changed_files=200,
        oversized_diff_path="app/secret.py",
    )
    assert diff_reason is not None
    assert "diff" in diff_reason


def test_audit_metadata_never_includes_raw_payload() -> None:
    text = "message contains password=left-unchanged"
    text_result = scan_outbound_text(
        text,
        location="message.body",
        high_security_mode=False,
    )
    metadata = text_result.audit_metadata()

    assert "original_content" not in str(metadata).lower()
    assert "originalContent" not in str(metadata)
    assert text not in str(metadata)
    assert metadata["decision"] == "allow"

    blocked = scan_outbound_text(
        "please post password=synthetic-blocked-value",
        location="comment.body",
        high_security_mode=True,
    )
    blocked_metadata = blocked.audit_metadata()
    assert "synthetic-blocked-value" not in str(blocked_metadata)
    assert blocked_metadata["findingCategories"] == ["credential"]
    assert blocked_metadata["findingLocations"] == ["comment.body"]


def test_audit_metadata_sanitizes_caller_controlled_locations() -> None:
    """MoonMind#809: a location carrying secret text must not leak via audit."""
    from moonmind.security.outbound_scan import is_binary_git_diff_marker

    blocked = scan_outbound_text(
        "please post password=synthetic-location-secret",
        location="artifact/password=synthetic-location-secret",
        high_security_mode=True,
    )
    assert blocked.allowed is False
    metadata = blocked.audit_metadata()
    assert "synthetic-location-secret" not in str(metadata)
    assert metadata["findingLocations"] == ["artifact/password=[REDACTED]"]
    assert "synthetic-location-secret" not in "; ".join(
        metadata["sanitizedDiagnostics"]
    )

    assert is_binary_git_diff_marker("Binary files a/b.bin and b/b.bin differ\n")
    assert not is_binary_git_diff_marker("diff --git a/app.py b/app.py\n")
    assert not is_binary_git_diff_marker("")

    from moonmind.security.outbound_scan import push_scan_coverage_error

    binary_reason = push_scan_coverage_error(
        commit_range="origin/main..feature",
        commit_metadata_len=10,
        max_commit_metadata_chars=100_000,
        changed_file_count=1,
        max_changed_files=200,
        binary_diff_path="assets/blob.bin",
    )
    assert binary_reason is not None
    assert "is binary and was not inspected" in binary_reason


# Assembled at runtime so the test source holds no secret-shaped literal.
_BODY = "Ab12Cd34Ef56Gh78Ij90"
_PROVIDER_TOKENS = {
    "anthropic": "sk-" + "ant-api03-" + _BODY * 4,
    "openai_project": "sk-" + "proj-" + _BODY * 3,
    "openai_legacy": "sk-" + _BODY * 2,
    "openrouter": "sk-" + "or-v1-" + _BODY * 3,
    "gitlab": "gl" + "pat-" + _BODY,
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0In0" + "." + _BODY,
    "github": "gh" + "p_" + _BODY * 2,
    "google": "AI" + "za" + _BODY * 2,
    "aws": "AK" + "IA" + "ABCDEFGHIJ234567",
    "atlassian": "ATA" + "TT" + _BODY * 2,
    "slack": "xo" + "xb-" + "1234567890-" + _BODY,
}


def _env_line(key: str, value: str, *, export: bool = False) -> str:
    return ("export " if export else "") + key + "=" + value


def _assert_blocked(text: str, location: str = "git.push.diff:.env") -> None:
    result = scan_outbound_text(text, location=location, high_security_mode=True)

    assert result.decision == "block", text
    assert result.allowed is False
    dumped = str(result.model_dump())
    for token in _PROVIDER_TOKENS.values():
        assert token not in dumped


@pytest.mark.parametrize(
    "text",
    [
        _env_line(
            "OPENAI_" + "API_KEY", _PROVIDER_TOKENS["openai_project"], export=True
        ),
        _env_line("ANTHROPIC_" + "API_KEY", _PROVIDER_TOKENS["anthropic"]),
        _env_line("DB_" + "PASSWORD", "s3cr3t-db-pass"),
        _env_line("GITLAB_" + "TOKEN", "plain-gitlab-value-123"),
    ],
    ids=["exported-openai-key", "anthropic-key", "db-password", "gitlab-token"],
)
def test_env_file_assignments_with_prefixed_keys_block(text: str) -> None:
    _assert_blocked(text)


@pytest.mark.parametrize(
    "text",
    [
        '{"api_' + 'key": "' + _PROVIDER_TOKENS["anthropic"] + '"}',
        '{"client_' + 'secret": "opaque-client-value-42"}',
        '{"OPENAI_' + 'API_KEY":"opaque-value-42"}',
        json.dumps({"payload": '{"db_' + 'password": "nested-value-42"}'}),
    ],
    ids=[
        "provider-token-value",
        "client-secret",
        "env-style-key",
        "nested-json-string",
    ],
)
def test_json_quoted_secret_keys_block(text: str) -> None:
    _assert_blocked(text, location="repo.create_pr.body")


@pytest.mark.parametrize(
    "text",
    [
        "oauth:\n  client_" + "secret: 9f8e7d6c5b4a3210\n",
        "  gitlab_" + "token: " + _PROVIDER_TOKENS["gitlab"] + "\n",
        "anthropic_api_" + "key: '" + _PROVIDER_TOKENS["anthropic"] + "'\n",
    ],
    ids=["client-secret", "gitlab-token", "quoted-anthropic-key"],
)
def test_yaml_secret_keys_block(text: str) -> None:
    _assert_blocked(text, location="git.push.diff:config.yaml")


@pytest.mark.parametrize("name", sorted(_PROVIDER_TOKENS))
def test_each_bare_provider_token_blocks(name: str) -> None:
    _assert_blocked(
        f"Here is the value {_PROVIDER_TOKENS[name]} for later.",
        location="issue.comment.body",
    )


def test_push_gate_bundle_blocks_committed_env_file() -> None:
    result = scan_outbound_bundle(
        [
            OutboundBundleItem(
                location="git.push.commit_metadata", content="Add config"
            ),
            OutboundBundleItem(
                location="git.push.diff:.env",
                content="+"
                + _env_line("ANTHROPIC_" + "API_KEY", _PROVIDER_TOKENS["anthropic"]),
            ),
        ],
        high_security_mode=True,
    )

    assert result.decision == "block"
    assert {finding.location for finding in result.findings} == {"git.push.diff:.env"}
    assert _PROVIDER_TOKENS["anthropic"] not in str(result.model_dump())


@pytest.mark.parametrize(
    "text",
    [
        "The token is refreshed every hour; pass a token to the API.",
        "def get_token(self): return self._token",
        "Set OPENAI_API_KEY in your environment before running the agent.",
        "secret_name: my-secret\ntoken_url: https://oauth2.example.com/token\n",
        'password: str\napi_key = os.environ["OPENAI_API_KEY"]\n',
        "client = Client(api_key=api_key, timeout=5)\n",
        "env:\n  GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n",
        "Anthropic keys start with sk-ant- and GitLab ones with glpat-.",
        "password=[REDACTED] and api_key: [REDACTED]",
    ],
    ids=[
        "prose-mentioning-token",
        "getter-method",
        "setup-instructions",
        "setting-names",
        "annotation-and-environ-lookup",
        "keyword-argument-name",
        "actions-secret-expression",
        "prefix-only-prose",
        "redacted-markers",
    ],
)
def test_prose_and_code_without_a_secret_value_stay_allowed(text: str) -> None:
    result = scan_outbound_text(text, location="comment.body", high_security_mode=True)

    assert result.decision == "allow", result.findings


@pytest.mark.parametrize("separator", [" => ", " := ", " == ", "=>", ":="])
def test_credential_findings_never_retain_the_assigned_value(separator: str) -> None:
    plaintext = "opaque-pass-value-42"
    text = "'pass" + "word'" + separator + "'" + plaintext + "'"

    result = scan_outbound_text(text, location="comment.body", high_security_mode=True)

    assert result.decision == "block"
    assert plaintext not in str(result.model_dump())


def test_unterminated_private_key_headers_scan_in_linear_time() -> None:
    header = "-----BEGIN " + "PRIVATE KEY-----\n"
    started = time.perf_counter()

    result = scan_outbound_text(
        header * 20_000, location="comment.body", high_security_mode=True
    )

    # A lazy BEGIN...END pattern rescans to the end for every header: ~45s.
    assert time.perf_counter() - started < 5
    assert result.decision == "allow"
