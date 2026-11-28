"""Shared terms for the ``mm_title`` workflow-title search attribute.

Temporal SQL (PostgreSQL) advanced visibility supports neither the ``LIKE``
operator nor substring matching, and the custom-attribute budget leaves only
the ``mm_title`` ``KeywordList`` for titles. KeywordList ``=`` tests membership,
so ``mm_title`` holds two kinds of terms:

* the title's lowercased word tokens (``tokenize_title``), which runs indexed
  before trigrams existed also carry, and
* ``g:``-prefixed character trigrams of the normalized title
  (``title_trigrams``), so the Title filter can find text anywhere in a title:
  a title contains ``"post-mer"`` only if it holds every trigram of it.

Trigram membership can match titles that hold every trigram but not the text,
so the executions list endpoint confirms each row against its display title.

The run workflow, the start path and SetTitle write ``title_search_terms``; the
executions list endpoint tokenizes the operator's filter text with the same
functions. Keep this module dependency-free (standard library only) so it is
safe to import inside the Temporal workflow sandbox.
"""

from __future__ import annotations

import json
import re

# Lowercased alphanumeric runs. Punctuation and whitespace are token
# boundaries, so "MM-823: post-merge" -> ["mm", "823", "post", "merge"].
_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")

# Defensive cap so an unexpectedly long title cannot blow past Temporal's
# per-search-attribute size limits. Titles are short in practice.
_MAX_TITLE_TOKENS = 50
_MAX_TITLE_TOKEN_LENGTH = 200

TITLE_TRIGRAM_PREFIX = "g:"
_TRIGRAM_LENGTH = 3
# Only the start of a long title is indexed as trigrams. 120 ASCII characters
# give at most 118 trigrams of 8 encoded bytes each (about 950 bytes).
_MAX_TRIGRAM_SOURCE_CHARACTERS = 120
# Temporal rejects a search attribute value whose JSON payload exceeds
# frontend.searchAttributesSizeOfValueLimit, 2 KiB by default; MoonMind's
# dynamic config does not raise it. Rejection would fail the start or the
# workflow's upsert, so the whole mm_title value is held to three quarters of
# that, measured as the SDK encodes it (compact JSON with non-ASCII escaped as
# \uXXXX, up to 12 bytes per character).
MAX_TITLE_SEARCH_TERMS_BYTES = 1536


def tokenize_title(text: str | None) -> list[str]:
    """Return the deduplicated, lowercased word tokens of ``text``.

    Order is preserved and duplicates are dropped. Returns an empty list for
    blank input or input with no alphanumeric content.
    """
    if not text:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TITLE_TOKEN_RE.findall(str(text).lower()):
        if len(match) > _MAX_TITLE_TOKEN_LENGTH:
            continue
        if match in seen:
            continue
        seen.add(match)
        tokens.append(match)
        if len(tokens) >= _MAX_TITLE_TOKENS:
            break
    return tokens


def normalize_title_text(text: str | None) -> str:
    """Casefold ``text``, collapse whitespace to single spaces, keep punctuation."""
    if not text:
        return ""
    return _WHITESPACE_RE.sub(" ", str(text).casefold()).strip()


def title_trigrams(text: str | None) -> list[str]:
    """Return the deduplicated ``g:`` trigrams of the normalized ``text``.

    Only the first 120 normalized characters contribute. Text shorter than
    three normalized characters has no trigrams.
    """
    normalized = normalize_title_text(text)[:_MAX_TRIGRAM_SOURCE_CHARACTERS]
    trigrams: dict[str, None] = {}
    for start in range(len(normalized) - _TRIGRAM_LENGTH + 1):
        gram = normalized[start : start + _TRIGRAM_LENGTH]
        trigrams[TITLE_TRIGRAM_PREFIX + gram] = None
    return list(trigrams)


def title_search_terms(text: str | None) -> list[str]:
    """Return the ``mm_title`` value: word tokens first, then trigrams.

    Terms are kept in that order until the encoded value would exceed
    ``MAX_TITLE_SEARCH_TERMS_BYTES``, so word matching always survives and only
    the tail of a very long non-ASCII title loses trigrams.
    """
    terms: list[str] = []
    encoded_size = len("[]")
    for term in (*tokenize_title(text), *title_trigrams(text)):
        term_size = len(json.dumps(term)) + (1 if terms else 0)
        if encoded_size + term_size > MAX_TITLE_SEARCH_TERMS_BYTES:
            break
        terms.append(term)
        encoded_size += term_size
    return terms
