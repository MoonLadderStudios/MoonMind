import json
import os
from unittest.mock import patch

import pytest

from moonmind.utils.logging import (
    SecretRedactor,
    _is_non_secret_sentinel,
    _is_sensitive_key,
    _secret_variants,
    redact_profile_file_templates,
    redact_sensitive_payload,
    redact_sensitive_text,
    scrub_github_tokens,
)

@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("token", True),
        ("my_secret", True),
        ("auth_key", True),
        ("credential_file", True),
        ("API_PASSWORD", True),
        ("normal_string", False),
        ("not_a_tok", False),
        ("random_word", False),
    ],
)
def test_is_sensitive_key(key, expected):
    assert _is_sensitive_key(key) is expected

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("FALSE", True),
        (" None ", True),
        ("null", True),
        ("YES", True),
        ("random_word", False),
        ("true_but_not", False),
        ("", False),
    ],
)
def test_is_non_secret_sentinel(value, expected):
    assert _is_non_secret_sentinel(value) is expected


@pytest.mark.parametrize(
    ("input_text", "expected_text"),
    [
        (
            "Here is my ghp_abc123DEF456ghi789JKL012mno345PQR678 token",
            "Here is my [REDACTED] token",
        ),
        (
            "Multiple: ghp_abc123DEF456ghi789JKL012mno345PQR678 and gho_xyz987UVW654rst321OPQ098lmn765ABC321",
            "Multiple: [REDACTED] and [REDACTED]",
        ),
        (
            "Not a token: gh_abc123DEF456ghi789JKL012mno345PQR678",
            "Not a token: gh_abc123DEF456ghi789JKL012mno345PQR678",
        ),
        ("", ""),
        (None, ""),
    ],
    ids=["single-token", "multiple-tokens", "unrecognized-prefix", "empty", "none"],
)
def test_scrub_github_tokens(input_text, expected_text):
    assert scrub_github_tokens(input_text) == expected_text


def test_shared_redaction_preserves_native_atlassian_token_coverage():
    token = "ATATT" + "synthetic_token-value_123456789"
    text = f"provider request failed: {token}"
    assert scrub_github_tokens(text) == "provider request failed: [REDACTED]"
    assert redact_sensitive_text(text) == "provider request failed: [REDACTED]"
    assert redact_sensitive_payload({"message": text}) == {
        "message": "provider request failed: [REDACTED]"
    }
    assert redact_sensitive_text("ATATTshort") == "ATATTshort"


@pytest.mark.parametrize(
    "token",
    ["AIza" + "a" * 32, "AKIA" + "A" * 16],
    ids=["google-api-token", "aws-access-key"],
)
def test_cloud_tokens_in_serialized_log_messages_are_redacted(token):
    text = json.dumps({"message": "provider request failed\n" + token})
    safe = redact_sensitive_text(text)
    assert token not in safe
    assert "provider request failed" in safe


@pytest.mark.parametrize(
    ("text", "expected"),
    [("hello", ["hello", "aGVsbG8="]), ("hello world", ["hello world", "hello+world"])],
)
def test_secret_variants(text, expected):
    variants = _secret_variants(text)
    assert expected[0] in variants
    assert expected[1] in variants

def test_secret_redactor_init():
    redactor = SecretRedactor(secrets=["my_secret", "true", "", "another_secret"])

    # Sentinels and empty strings are ignored.
    assert "true" not in redactor._secrets
    assert "" not in redactor._secrets

    # Base variants and other variants should be in the list
    assert "my_secret" in redactor._secrets
    assert "another_secret" in redactor._secrets
    assert "bXlfc2VjcmV0" in redactor._secrets
    assert "YW5vdGhlcl9zZWNyZXQ=" in redactor._secrets

    # Secrets should be sorted by length descending
    lengths = [len(s) for s in redactor._secrets]
    assert lengths == sorted(lengths, reverse=True)

@patch.dict(
    os.environ,
    {"API_TOKEN": "my_super_secret", "NORMAL_VAR": "just_a_value"},
    clear=True,
)
def test_secret_redactor_from_environ():
    redactor = SecretRedactor.from_environ(extra_secrets=["extra_secret"])

    assert "my_super_secret" in redactor._secrets
    assert "extra_secret" in redactor._secrets
    assert "just_a_value" not in redactor._secrets

    # also checking that variants are generated
    assert "bXlfc3VwZXJfc2VjcmV0" in redactor._secrets  # base64 of my_super_secret

def test_secret_redactor_ignores_trivially_short_values():
    redactor = SecretRedactor(secrets=["0", "1", "ab", "abc", "abcd", "my_secret"])

    # Values shorter than the minimum redactable length are dropped: they carry
    # no secret entropy and would over-redact unrelated content.
    assert "0" not in redactor._secrets
    assert "1" not in redactor._secrets
    assert "ab" not in redactor._secrets
    assert "abc" not in redactor._secrets

    # Values at or above the threshold are still registered.
    assert "abcd" in redactor._secrets
    assert "my_secret" in redactor._secrets

    # Short values must not corrupt normal text (digits, issue keys, shas).
    assert redactor.scrub("MM-1139 at line 601, sha 3e6fe59b7") == (
        "MM-1139 at line 601, sha 3e6fe59b7"
    )

@patch.dict(
    os.environ,
    {
        "OMNIGENT_AUTH_ENABLED": "0",
        "MOONMIND_ALLOW_LOCAL_ENCRYPTION_KEY_GENERATION": "1",
        "API_TOKEN": "my_super_secret_token",
    },
    clear=True,
)
def test_secret_redactor_from_environ_boolean_flags_do_not_poison_digits():
    redactor = SecretRedactor.from_environ()

    # Boolean-flag env vars with sensitively-named keys must not register
    # "0"/"1" as redaction targets.
    assert "0" not in redactor._secrets
    assert "1" not in redactor._secrets

    # Real secrets are still scrubbed; digit-bearing text is left intact.
    scrubbed = redactor.scrub(
        "Assessment Complete: MM-1139 — NOT_IMPLEMENTED (my_super_secret_token)"
    )
    assert "MM-1139" in scrubbed
    assert "NOT_IMPLEMENTED" in scrubbed
    assert "my_super_secret_token" not in scrubbed

def test_secret_redactor_scrub():
    redactor = SecretRedactor(secrets=["my_secret"])

    assert redactor.scrub("This is my_secret don't tell") == "This is *** don't tell"
    assert redactor.scrub("No secrets here") == "No secrets here"
    assert redactor.scrub("") == ""
    assert redactor.scrub(None) == ""

def test_secret_redactor_scrub_sequence():
    redactor = SecretRedactor(secrets=["my_secret"])

    result = redactor.scrub_sequence(["This is my_secret", "No secrets"])
    assert result == ["This is ***", "No secrets"]

def test_redact_sensitive_text_redacts_auth_paths_without_regex_backtracking():
    repeated_path = "/home/app/.codex-auth/" + ("auth-volume/" * 200)

    result = redact_sensitive_payload(f"token=sk-test in {repeated_path}")

    assert result == "token=[REDACTED] in [REDACTED_AUTH_PATH]"


def test_redact_sensitive_text_preserves_codex_event_name_but_scrubs_auth_paths():
    text = "session.codex_approval_mode /home/app/.codex/auth.json C:\\Users\\app\\.claude\\credentials.json .codex/auth.json"
    assert redact_sensitive_text(text) == (
        "session.codex_approval_mode [REDACTED_AUTH_PATH] "
        "[REDACTED_AUTH_PATH] [REDACTED_AUTH_PATH]"
    )


@pytest.mark.parametrize(
    "basename",
    [
        ".codex-auth",
        "codex-auth.json",
        ".claude-auth",
        "claude-auth.json",
        "runtime-codex-auth-home",
        "auth-volume-generation-1",
    ],
)
def test_redact_sensitive_text_scrubs_relative_auth_basenames(basename):
    assert redact_sensitive_text(basename) == "[REDACTED_AUTH_PATH]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "api_key=\"raw-secret\" password: 'other-secret'",
            "api_key=[REDACTED] password: [REDACTED]",
        ),
        ("Authorization: [REDACTED]", "Authorization: [REDACTED]"),
        ("Cookie: session=private-value", "Cookie: [REDACTED]"),
        (
            "Set-Cookie: session=private-value; Secure; HttpOnly",
            "Set-Cookie: [REDACTED]",
        ),
    ],
    ids=[
        "assignment-separators",
        "already-redacted",
        "cookie-header",
        "set-cookie-header",
    ],
)
def test_redact_sensitive_text_preserves_secret_assignment_separators(text, expected):
    assert redact_sensitive_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "passwd=private-value",
        "authorization=private-value",
        "cookie=private-value",
        "session=private-value",
        "session_id='private-value'",
        "Cookie: session=private-value; identity=private-value",
        "Set-Cookie: identity=private-value; Secure; HttpOnly",
        "xoxb-1234567890-1234567890-private-value",
        "xoxp-1234567890-1234567890-private-value",
    ],
    ids=[
        "passwd",
        "authorization",
        "cookie-assignment",
        "session-assignment",
        "quoted-session",
        "cookie-header",
        "set-cookie-header",
        "slack-bot",
        "slack-user",
    ],
)
def test_redact_sensitive_text_scrubs_review_credentials(text):
    redacted = redact_sensitive_text(text)
    assert "private-value" not in redacted
    assert "[REDACTED]" in redacted


def test_redact_sensitive_text_redacts_private_keys_without_regex_backtracking():
    private_key = (
        "prefix -----BEGIN PRIVATE KEY-----"
        + ("-----BEGIN PRIVATE KEY-----" * 200)
        + "-----END PRIVATE KEY----- suffix"
    )

    result = redact_sensitive_payload(private_key)

    assert result == "prefix [REDACTED_PRIVATE_KEY] suffix"

def test_redact_profile_file_templates_redacts_nested_content_fields():
    raw_secret = "sk-template-raw-secret"

    result = redact_profile_file_templates(
        [
            {
                "path": "/tmp/config.toml",
                "content_template": {"api_key": raw_secret, "model": "gpt-test"},
            },
            {
                "path": "/tmp/legacy.json",
                "contentTemplate": {"token": raw_secret},
            },
            {
                "path": "/tmp/plain.txt",
                "content": f"token={raw_secret}",
            },
        ]
    )

    assert raw_secret not in repr(result)
    assert result[0]["content_template"]["api_key"] == "[REDACTED]"
    assert result[0]["content_template"]["model"] == "gpt-test"
    assert result[1]["contentTemplate"]["token"] == "[REDACTED]"
    assert result[2]["content"] == "[REDACTED]"

def test_redact_sensitive_payload_preserves_auth_readiness_metadata_string():
    payload = {
        "auth_readiness": "launch_ready",
        "nested": {"authreadiness": "connected"},
    }

    assert redact_sensitive_payload(payload) == payload


def test_credential_redaction_keeps_path_prose_but_diagnostics_still_hide_it():
    from moonmind.utils.logging import redact_credential_text, redact_sensitive_text

    instruction = 'Read ~/.codex/AGENTS.md before editing.'
    assert redact_credential_text(instruction) == instruction
    assert '~/.codex/AGENTS.md' not in redact_sensitive_text(instruction)
    secret = 'OPENAI_API_KEY=synthetic-secret-value'
    assert 'synthetic-secret-value' not in redact_credential_text(secret)
    assert 'synthetic-secret-value' not in redact_sensitive_text(secret)


# Assembled at runtime so the test source holds no token-shaped literal.
_SHAPE_BODY = "Ab12Cd34Ef56Gh78Ij90"
_JWT_PARTS = ("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjM0In0", _SHAPE_BODY)
_CREDENTIAL_SHAPES = {
    "anthropic": "sk-" + "ant-api03-" + _SHAPE_BODY * 4,
    "openai_project": "sk-" + "proj-" + _SHAPE_BODY * 3,
    "openai_legacy": "sk-" + _SHAPE_BODY * 2,
    "gitlab": "gl" + "pat-" + _SHAPE_BODY,
    "openrouter": "sk-" + "or-v1-" + _SHAPE_BODY * 3,
    "jwt": ".".join(_JWT_PARTS),
    "github": "gh" + "p_" + _SHAPE_BODY * 2,
    "google": "AI" + "za" + _SHAPE_BODY * 2,
    "aws": "AK" + "IA" + "ABCDEFGHIJ234567",
    "atlassian": "ATA" + "TT" + _SHAPE_BODY * 2,
    "slack": "xo" + "xb-" + "1234567890-" + _SHAPE_BODY,
}


@pytest.mark.parametrize("name", sorted(_CREDENTIAL_SHAPES))
def test_redactor_masks_each_owned_credential_shape(name):
    token = _CREDENTIAL_SHAPES[name]
    text = f"provider call failed with {token} in the response"

    safe = redact_sensitive_text(text)

    assert token not in safe
    assert safe.startswith("provider call failed with ")
    assert safe.endswith(" in the response")


@pytest.mark.parametrize("flag", ["--api-key", "--token", "--password", "--secret"])
def test_redactor_masks_space_separated_credential_flags(flag):
    secret = "opaque-flag-value-42"

    safe = redact_sensitive_text(f"exec: tool {flag} {secret} --model large")

    assert secret not in safe
    assert safe == f"exec: tool {flag} [REDACTED] --model large"


def test_redactor_leaves_credential_flags_without_a_value_alone():
    text = "run: tool --token --verbose\nretry with --password-file creds.txt --token-url https://x"

    assert redact_sensitive_text(text) == text


@pytest.mark.parametrize("separator", [" => ", " := ", " == ", "=>", ":="])
def test_redactor_consumes_every_assignment_operator_the_scanner_accepts(separator):
    plaintext = "opaque-pass-value-42"

    safe = redact_sensitive_text("'pass" + "word'" + separator + "'" + plaintext + "'")

    assert plaintext not in safe
    assert safe.startswith("'pass" + "word'" + separator)
