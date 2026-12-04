"""Owner of the credential shapes MoonMind recognises in text.

The outbound scan, the shared log and evidence redactor, and the validators
that refuse secret material all read provider token shapes, private-key armor,
authorization headers and the secret key-name matcher from this module, so a
new provider or key spelling reaches every consumer at once. Standard library
only: ``moonmind.utils.logging`` and Temporal workflow modules import it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TokenShape:
    """One provider credential, as a distinctive prefix and a full-value body."""

    name: str
    prefix: str
    body: str


# Serialized logs put a ``\n`` escape straight before a token, so a prefix
# never requires a word boundary. Short prefixes (``sk-``, ``ghp_``) still
# refuse a preceding letter or digit, which keeps ``disk-test-...`` or
# ``sighs_...`` from reading as credentials.
_AFTER_SEPARATOR = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))"
_OPENAI_LEGACY = r"sk-(?=[A-Za-z0-9]{20})"

TOKEN_SHAPES: tuple[TokenShape, ...] = (
    TokenShape(
        "github",
        _AFTER_SEPARATOR + r"(?i:gh[pousr]|github_pat)_",
        r"[A-Za-z0-9_-]{20,}",
    ),
    # Named ``sk-`` prefixes are distinctive enough for a short body.
    TokenShape("anthropic", _AFTER_SEPARATOR + r"sk-ant-", r"[A-Za-z0-9_-]{8,}"),
    TokenShape(
        "openai",
        _AFTER_SEPARATOR + r"sk-(?:proj|svcacct|admin|live|test)-",
        r"[A-Za-z0-9_-]{8,}",
    ),
    TokenShape("openrouter", _AFTER_SEPARATOR + r"sk-or-", r"[A-Za-z0-9_-]{8,}"),
    TokenShape("openai_legacy", _AFTER_SEPARATOR + _OPENAI_LEGACY, r"[A-Za-z0-9]{20,}"),
    TokenShape(
        "openai_session",
        _AFTER_SEPARATOR + r"sess-(?=[A-Za-z0-9]{20})",
        r"[A-Za-z0-9]{20,}",
    ),
    TokenShape("gitlab", r"gl(?:pat|dt|rt|ptt)-", r"[A-Za-z0-9_.-]{20,}"),
    TokenShape("google", r"AIza", r"[A-Za-z0-9_-]{16,}"),
    TokenShape("aws_access_key", r"AKIA", r"[A-Z0-9]{16}"),
    TokenShape("atlassian", r"ATATT", r"[A-Za-z0-9_=+/-]{20,}"),
    TokenShape("slack", r"(?i:xox[baprs])-", r"[A-Za-z0-9-]{10,}"),
    TokenShape(
        "jwt", r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}", r"(?:\.[A-Za-z0-9_-]*)?"
    ),
)

# A complete, plausible provider token. Redaction and blocking use this form,
# so documentation that merely names a prefix (``sk-ant-``) stays readable.
PROVIDER_TOKEN = "|".join(f"(?:{shape.prefix}{shape.body})" for shape in TOKEN_SHAPES)
PROVIDER_TOKEN_PATTERN = re.compile(PROVIDER_TOKEN)

# A provider prefix and whatever token characters follow it, however short.
# Validators that refuse any trace of a credential search with this; its span
# covers the whole token, so substituting it is a complete redaction.
PROVIDER_TOKEN_PREFIX = (
    "(?:" + "|".join(shape.prefix for shape in TOKEN_SHAPES) + r")[A-Za-z0-9_.=+/-]*"
)
PROVIDER_TOKEN_PREFIX_PATTERN = re.compile(PROVIDER_TOKEN_PREFIX)

# Private-key armor, with or without the closing dashes of the BEGIN line.
PRIVATE_KEY_HEADER = r"(?i:-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?:-----)?)"
PRIVATE_KEY_HEADER_PATTERN = re.compile(PRIVATE_KEY_HEADER)
# The armor label is captured so a redactor can find the matching footer.
PRIVATE_KEY_BEGIN_PATTERN = re.compile(
    r"-----BEGIN (?P<label>(?:[A-Z0-9]+ )*PRIVATE KEY)\b(?:-----)?", re.IGNORECASE
)
PRIVATE_KEY_BLOCK_PATTERN = re.compile(
    r"(?is)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PRIVATE_KEY_ARMOR_BEGIN = re.compile(r"(?i)-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_PRIVATE_KEY_ARMOR_END = re.compile(r"(?i)-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----")


def find_private_key_blocks(text: str) -> list[str]:
    """Return each complete private-key block, BEGIN armor through the next END.

    Pairing a header with the next footer reads the text once. A lazy
    BEGIN...END pattern rescans to the end for every header without a footer,
    which takes quadratic time on text that repeats the header.
    """

    blocks = []
    position = 0
    while (begin := _PRIVATE_KEY_ARMOR_BEGIN.search(text, position)) is not None:
        end = _PRIVATE_KEY_ARMOR_END.search(text, begin.end())
        if end is None:
            break
        blocks.append(text[begin.start() : end.end()])
        position = end.end()
    return blocks


AUTHORIZATION_HEAD = (
    r"(?i)\b(?:(?:proxy-)?authorization\s*[:=]\s*(?:basic|token|bearer)\s+|bearer\s+)"
)
AUTHORIZATION_PATTERN = re.compile(AUTHORIZATION_HEAD + r"[A-Za-z0-9._~+/=-]+")

# Words that make a key name secret-bearing. ``OPENAI_API_KEY``,
# ``DB_PASSWORD``, ``clientSecret`` and ``x-api-key`` all qualify because the
# key may carry any prefix. Blocking uses the credential words alone: a
# ``Session:`` or ``Cookie:`` label in prose is common, and authorization
# headers have their own shape above. Redaction also covers the rest.
CREDENTIAL_KEY_WORDS = (
    r"token|password|passwd|secret|(?:api|access|private|secret)[_-]?key|credentials?"
)
SECRET_KEY_WORDS = CREDENTIAL_KEY_WORDS + r"|session|cookie|authorization"
_KEY_CHARS = r"[A-Z0-9_.-]"
# A key name, optionally quoted (JSON, YAML, escaped JSON inside a string),
# containing a secret word anywhere. Groups: ``quote`` and ``key``. Redaction
# uses this wide form; it is case-insensitive through ``(?i)``.
SECRET_ASSIGNMENT_KEY = (
    rf"(?i)(?<!{_KEY_CHARS})(?P<quote>\\*[\"'])?"
    rf"(?P<key>{_KEY_CHARS}{{0,80}}(?:{SECRET_KEY_WORDS}){_KEY_CHARS}{{0,80}})"
    r"(?(quote)(?P=quote))"
)
# The narrower key used to block content: the secret word ends the key, so
# ``token_url`` or ``secret_name`` configuration does not count as a secret.
_SECRET_KEY_ENDING = (
    rf"(?<!{_KEY_CHARS})(?P<quote>\\*[\"'])?"
    rf"(?P<key>{_KEY_CHARS}{{0,80}}(?:{CREDENTIAL_KEY_WORDS}))(?!{_KEY_CHARS})"
    r"(?(quote)(?P=quote))"
)
SECRET_ASSIGNMENT_PATTERN = re.compile(
    "(?i)"
    + _SECRET_KEY_ENDING
    + r"(?P<separator>[ \t]*(?:=>|[:=]=?)[ \t]*(?:\r?\n[ \t]*)?)"
    + r"(?P<value>\\+\"[^\"\r\n]*?\\+\"|\"(?:\\.|[^\"\\\r\n])*\""
    + r"|'(?:\\.|[^'\\\r\n])*'|[^\s,;\"'`]+)"
)
# A command-line credential flag and its space-separated value
# (``--api-key VALUE``). The flag name must end in a secret word, so
# ``--password-file`` or ``--token-url`` keep their arguments.
SECRET_FLAG_PATTERN = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])(?P<flag>--?(?:[a-z0-9]+[-_])*(?:{SECRET_KEY_WORDS}))"
    r"(?P<gap>[ \t]+)(?P<value>(?!-)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s\"']+))"
)

# Values that name or compute a secret instead of carrying one.
_REFERENCE_VALUE = re.compile(r"(?i)^(?:\$|\{\{|<|%\(|(?:env|secret|vault|ref)://)")
# A call or subscript (``getpass()``, ``os.environ[``), possibly cut short
# where the value pattern stops at a quote or comma, and a format field
# (``{token}``). Brackets elsewhere are ordinary password characters. The
# ``^`` here and in the placeholder pattern is redundant under ``match`` and
# ``fullmatch``, but CodeQL reads an unanchored pattern as a search and reports
# it as polynomial.
_EXPRESSION_HEAD = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*[(\[]")
_ATTRIBUTE_ACCESS = re.compile(r"\.[A-Za-z_][A-Za-z0-9_]*")
_FORMAT_FIELD = re.compile(r"\{[A-Za-z_][A-Za-z0-9_.]*\}")
_NON_SECRET_SCALAR = re.compile(r"(?i)^(?:true|false|null|none|nil|yes|no|on|off|~)$")
# Complete redaction sentinels (``[REDACTED]``, ``[REDACTED_PRIVATE_KEY]``,
# ``MOONMIND-REDACTED``) and masks (``****``). A password that merely
# contains the word is still a password.
_PLACEHOLDER_VALUE = re.compile(
    r"(?i)^(?:\[REDACTED(?:_[A-Z0-9]+)*\]|(?:[A-Z0-9]+[-_])?REDACTED|[*x.\-]+)$"
)
_ENV_NAME_VALUE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
# Names code assigns or annotates: ``settings.api_key``, ``new_password``,
# ``_token``, ``SecretStr`` and builtin types. A plain word such as
# ``postgres`` stays a literal because configuration files hold those.
_IDENTIFIER_VALUE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CODE_NAME_VALUE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*\.)+[A-Za-z_][A-Za-z0-9_]*$"
    r"|^_?[a-z][a-z0-9]*(?:_[a-z0-9]+)+$|^_[A-Za-z0-9_]*$"
    r"|^(?:[A-Z][a-z0-9]+){2,}$"
    r"|^(?:str|bytes|int|float|bool|dict|list|object|any)$"
)


def _is_code_expression(value: str) -> bool:
    """Return whether an unquoted value is a call, subscript or format field."""

    if _FORMAT_FIELD.fullmatch(value):
        return True
    head = _EXPRESSION_HEAD.match(value)
    if head is None:
        return False
    depth = 0
    index = head.end() - 1
    while index < len(value):
        char = value[index]
        if char in "([":
            depth += 1
        elif char in ")]":
            # Below zero closes the code that encloses the assignment.
            depth -= 1
        elif depth <= 0:
            # Between brackets only attribute access continues an expression,
            # so ``Pass[w0rd]2026`` stays a literal.
            access = _ATTRIBUTE_ACCESS.match(value, index)
            if access is None:
                return False
            index = access.end()
            continue
        index += 1
    return True


def assignment_carries_literal(match: re.Match[str]) -> bool:
    """Return whether a :data:`SECRET_ASSIGNMENT_PATTERN` match holds a value.

    References (``${TOKEN}``, ``{{ secrets.X }}``, ``env://``), calls and
    subscripts (``os.environ["X"]``, ``request.form.get(...)``), null-like scalars,
    placeholders, redaction sentinels, quoted environment variable names and
    names in code syntax (``password: str``, ``api_key=api_key,``) carry no
    secret. Everything else does, including a plain word in a ``.env`` line.
    """

    raw = match.group("value").lstrip("\\")
    quoted = raw[:1] in {'"', "'"}
    value = raw[1:-1] if quoted and len(raw) >= 2 and raw[-1] == raw[0] else raw
    value = value.rstrip("\\").strip()
    if (
        not any(char.isalnum() for char in value)
        or _PLACEHOLDER_VALUE.fullmatch(value)
        or _REFERENCE_VALUE.match(value)
    ):
        return False
    if quoted:
        return not _ENV_NAME_VALUE.match(value)
    separator = match.group("separator")
    if "\n" in separator and (value.endswith(":") or "=" in value):
        # An empty value followed by the next key, not a value on its own line.
        return False
    value = value.rstrip(":")
    if _is_code_expression(value) or _NON_SECRET_SCALAR.match(value):
        return False
    code_syntax = separator != separator.strip() or match.string[
        match.end() : match.end() + 1
    ] in {",", ")"}
    if separator.strip() == "==" and _IDENTIFIER_VALUE.match(value):
        return False
    return not (code_syntax and _CODE_NAME_VALUE.match(value))


def find_secret_assignments(text: str) -> list[re.Match[str]]:
    """Return secret key assignments in ``text`` that carry a literal value."""

    return [
        match
        for match in SECRET_ASSIGNMENT_PATTERN.finditer(text)
        if assignment_carries_literal(match)
    ]


SECRET_MATERIAL_PATTERN = re.compile(f"{PROVIDER_TOKEN_PREFIX}|{PRIVATE_KEY_HEADER}")
CREDENTIAL_VALUE_PATTERN = re.compile(f"{PROVIDER_TOKEN}|{PRIVATE_KEY_HEADER}")


def contains_secret_material(text: str) -> bool:
    """Return whether text holds any provider token prefix or private-key armor.

    Strict validators use this: even a truncated token is refused.
    """

    return bool(SECRET_MATERIAL_PATTERN.search(str(text or "")))


def contains_credential_value(text: str) -> bool:
    """Return whether text holds a complete provider token or private-key armor.

    Free text that may legitimately name a prefix, such as a pull request
    body explaining token formats, uses this instead.
    """

    return bool(CREDENTIAL_VALUE_PATTERN.search(str(text or "")))


def redact_provider_tokens(text: str, placeholder: str = "[REDACTED]") -> str:
    """Replace every complete provider token in ``text`` with ``placeholder``."""

    return PROVIDER_TOKEN_PATTERN.sub(placeholder, text)
