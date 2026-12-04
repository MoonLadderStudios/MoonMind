"""The single owner of credential shapes and the secret key-name matcher."""

from __future__ import annotations

import pytest

from moonmind.security.secret_shapes import (
    PROVIDER_TOKEN_PATTERN,
    contains_secret_material,
    find_private_key_blocks,
    find_secret_assignments,
    redact_provider_tokens,
)

# Samples are assembled at runtime so this file holds no token-shaped literal.
_BODY = "Ab12Cd34Ef56Gh78Ij90"
PROVIDER_SAMPLES = {
    "anthropic": "sk-" + "ant-api03-" + _BODY * 4,
    "openai_project": "sk-" + "proj-" + _BODY * 3,
    "openai_legacy": "sk-" + _BODY * 2,
    "openrouter": "sk-" + "or-v1-" + _BODY * 3,
    "gitlab": "gl" + "pat-" + _BODY,
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0In0" + "." + _BODY,
    "github": "gh" + "p_" + _BODY * 2,
    "github_fine_grained": "github" + "_pat_" + _BODY * 2,
    # A hyphenated body must be masked whole, not cut at its first hyphen.
    "github_hyphenated": "github" + "_pat_" + "secret-do-not-persist-" + _BODY,
    "google": "AI" + "za" + _BODY * 2,
    "aws": "AK" + "IA" + "ABCDEFGHIJ234567",
    "atlassian": "ATA" + "TT" + _BODY * 2,
    "slack": "xo" + "xb-" + "1234567890-" + _BODY,
}


@pytest.mark.parametrize("name", sorted(PROVIDER_SAMPLES))
def test_each_provider_shape_matches_a_complete_value(name: str) -> None:
    token = PROVIDER_SAMPLES[name]

    match = PROVIDER_TOKEN_PATTERN.search(f"value: {token} trailing")

    assert match is not None
    assert match.group(0) == token
    assert redact_provider_tokens(f"x {token} y") == "x [REDACTED] y"
    assert contains_secret_material(token)


def test_shapes_follow_serialized_newline_escapes() -> None:
    token = PROVIDER_SAMPLES["openai_legacy"]

    assert redact_provider_tokens("line\\n" + token) == "line\\n[REDACTED]"


@pytest.mark.parametrize(
    "text",
    [
        "disk-test-results-for-every-runner-here",
        "risk-assessment-framework-for-everyone",
        "sighs_and_groans_everywhere_all_day_long",
        "scikit sk-learn models",
        "Anthropic keys start with sk-ant- and GitLab ones with glpat-.",
        "max_tokens_per_minute_for_the_account",
    ],
    ids=[
        "disk-hyphenated-word",
        "risk-hyphenated-word",
        "underscored-words",
        "scikit-learn-prose",
        "prefix-only-prose",
        "max-tokens-identifier",
    ],
)
def test_ordinary_identifiers_are_not_tokens(text: str) -> None:
    assert PROVIDER_TOKEN_PATTERN.search(text) is None


def test_named_sk_prefixes_accept_short_bodies() -> None:
    assert PROVIDER_TOKEN_PATTERN.search(
        "provider said " + "sk-" + "proj-0123456789abc"
    )
    assert PROVIDER_TOKEN_PATTERN.search("sk-" + "test-") is None


def test_prefix_material_catches_truncated_tokens_for_strict_validators() -> None:
    assert contains_secret_material("gh" + "p_")
    assert contains_secret_material("sk-" + "ant-")
    assert contains_secret_material("-----BEGIN RSA PRIVATE KEY-----")
    assert not contains_secret_material("a plain status message")


def test_private_key_blocks_pair_each_header_with_the_next_footer() -> None:
    begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
    end = "-----END RSA " + "PRIVATE KEY-----"
    text = f"a {begin}\nAAA\n{end} b {begin}\n{begin}\nBBB\n{end} {begin} tail"

    assert find_private_key_blocks(text) == [
        f"{begin}\nAAA\n{end}",
        f"{begin}\n{begin}\nBBB\n{end}",
    ]
    assert find_private_key_blocks(begin + "\nunterminated") == []


def _assignment(key: str, separator: str, value: str) -> str:
    return f"{key}{separator}{value}"


@pytest.mark.parametrize(
    "text",
    [
        "export " + _assignment("OPENAI_" + "API_KEY", "=", "abcd1234efgh"),
        _assignment("DB_" + "PASSWORD", "=", "postgres"),
        _assignment('{"api_' + 'key"', ": ", '"hunter2value"}'),
        _assignment('{\\"api_' + 'key\\"', ": ", '\\"hunter2value\\"}'),
        "  " + _assignment("client_" + "secret", ": ", "9f8e7d6c5b4a"),
        _assignment("'pass" + "word'", " => ", "'abc123'"),
        _assignment("clientSec" + "ret", "=", "Zx9Yw8"),
        _assignment("x-api-" + "key", ": ", "k3y-value"),
        _assignment("pass" + "word", "=\n", "split-node-value"),
        _assignment("client_" + "secret", ":\n  ", "9f8e7d6c5b4a"),
        # Literal passwords may hold brackets or the word "redacted".
        _assignment("pass" + "word", "=", "P@ss(w0rd)2026"),
        _assignment("pass" + "word", "=", "Pass[w0rd]2026"),
        _assignment("pass" + "word", "=", "{w0rd}2026"),
        _assignment("pass" + "word", "=", '"NotRedacted123!"'),
        _assignment("api_" + "key", ": ", "redacted-but-real-42"),
    ],
    ids=[
        "export-env-key",
        "prefixed-env-key",
        "json-quoted-key",
        "escaped-json-key",
        "indented-yaml-key",
        "fat-arrow-separator",
        "camel-case-key",
        "header-key",
        "value-on-next-line",
        "yaml-value-on-next-line",
        "value-with-parentheses",
        "value-with-brackets",
        "value-with-braces",
        "value-containing-redacted",
        "value-starting-with-redacted",
    ],
)
def test_key_matcher_handles_prefixes_quoting_and_export(text: str) -> None:
    assert find_secret_assignments(text)


@pytest.mark.parametrize(
    "text",
    [
        "The token is refreshed every hour; pass a token to the API.",
        "def get_token(self): return self._token",
        _assignment("password", " = ", 'request.form.get("password")'),
        _assignment("password", ": ", "str"),
        _assignment("anthropic_api_" + "key", ": ", "SecretStr | None = None"),
        _assignment("self.github_" + "token", " = ", "github_token"),
        "Client(" + _assignment("api_" + "key", "=", "api_key") + ", timeout=5)",
        _assignment("token", ": ", "${{ secrets.GITHUB_TOKEN }}"),
        _assignment("GITHUB_" + "TOKEN", "=", '"${GITHUB_TOKEN}"'),
        _assignment("_GITHUB_" + "TOKEN_ENV", " = ", '"GITHUB_TOKEN"'),
        _assignment("token_" + "url", ": ", "https://oauth2.example.com/token"),
        _assignment("secret_" + "name", ": ", "my-secret"),
        _assignment("max_" + "tokens", ": ", "4096"),
        _assignment("pass" + "word", "=", "[REDACTED]"),
        _assignment("is_" + "secret", ": ", "true"),
        _assignment("api_" + "key", " = ", 'os.environ["OPENAI_API_KEY"]'),
        _assignment("pass" + "word", ": ", "<your-password>"),
        "if " + _assignment("token", " == ", "expected") + ":",
        _assignment("REDACTION_" + "TOKEN", " = ", '"MOONMIND-REDACTED"'),
        'markers = ("' + _assignment("token", "=", '", "') + 'password=")',
        _assignment("api_" + "key", ": ", '"****"'),
        _assignment("DB_" + "PASSWORD", "=\n", "OTHER_SETTING=1"),
        _assignment("pass" + "word", ":\n  ", "name: database"),
        _assignment("pass" + "word", " = ", "getpass()"),
        _assignment("api_" + "key", "=", "load_key(path).strip()"),
        "connect(" + _assignment("pass" + "word", "=", "get_password())"),
        _assignment("token", " = ", "tokens[0]"),
        'f"' + _assignment("token", "=", "{token}") + '"',
        _assignment("pass" + "word", "=", "[REDACTED_PRIVATE_KEY]"),
        _assignment("pass" + "word", "=", "REDACTED"),
    ],
    ids=[
        "prose-mentioning-token",
        "getter-method",
        "call-value",
        "type-annotation",
        "optional-type-annotation",
        "attribute-from-variable",
        "keyword-argument-name",
        "actions-secret-expression",
        "shell-variable-reference",
        "env-var-name-constant",
        "token-url-setting",
        "secret-name-setting",
        "max-tokens-setting",
        "redacted-marker",
        "boolean-flag",
        "environ-subscript",
        "angle-placeholder",
        "equality-comparison",
        "redaction-sentinel-constant",
        "quoted-key-markers",
        "masked-value",
        "empty-env-value",
        "yaml-nested-mapping",
        "getpass-call",
        "chained-call",
        "nested-call-argument",
        "list-subscript",
        "format-field",
        "named-redaction-marker",
        "bare-redacted-word",
    ],
)
def test_references_code_and_prose_carry_no_secret(text: str) -> None:
    assert find_secret_assignments(text) == []
