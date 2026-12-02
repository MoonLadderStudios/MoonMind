import pytest
from temporalio.common import SearchAttributeKey
from temporalio.converter import encode_typed_search_attribute_value

from moonmind.workflows.temporal.title_search import (
    MAX_TITLE_SEARCH_TERMS_BYTES,
    normalize_title_text,
    title_search_terms,
    title_trigrams,
    tokenize_title,
)


def test_tokenize_title_lowercases_and_splits_on_non_alphanumeric() -> None:
    assert tokenize_title("MM-823: Post-Merge Jira") == [
        "mm",
        "823",
        "post",
        "merge",
        "jira",
    ]


def test_tokenize_title_dedupes_preserving_order() -> None:
    assert tokenize_title("fix the fix") == ["fix", "the"]


def test_tokenize_title_handles_blank_and_punctuation_only() -> None:
    assert tokenize_title(None) == []
    assert tokenize_title("") == []
    assert tokenize_title("   ") == []
    assert tokenize_title("!!! ---") == []


def test_tokenize_title_caps_token_count() -> None:
    title = " ".join(f"word{i}" for i in range(120))
    tokens = tokenize_title(title)
    assert len(tokens) == 50
    assert tokens[0] == "word0"


def test_tokenize_title_skips_over_limit_tokens() -> None:
    long_token = "a" * 201
    assert tokenize_title(f"release {long_token} done") == ["release", "done"]


# MoonLadderStudios/MoonMind#5478: mm_title also carries "g:"-prefixed
# character trigrams so the Title filter can match any substring.


def test_normalize_title_text_casefolds_and_collapses_whitespace() -> None:
    assert normalize_title_text("  MM-823:\tPost-Merge\n\nJira  ") == (
        "mm-823: post-merge jira"
    )
    assert normalize_title_text("Straße") == "strasse"
    assert normalize_title_text(None) == ""
    assert normalize_title_text("   ") == ""


def test_title_trigrams_are_prefixed_deduplicated_and_ordered() -> None:
    assert title_trigrams("Post-Post") == [
        "g:pos",
        "g:ost",
        "g:st-",
        "g:t-p",
        "g:-po",
    ]
    assert title_trigrams("MM-82")[:2] == ["g:mm-", "g:m-8"]


def test_title_trigrams_span_whitespace_after_normalization() -> None:
    assert "g:a s" in title_trigrams("Jira   Sync")
    assert "g:ra " in title_trigrams("Jira\tSync")


def test_title_trigrams_need_three_normalized_characters() -> None:
    assert title_trigrams(None) == []
    assert title_trigrams("ab") == []
    assert title_trigrams("  a  ") == []
    assert title_trigrams("a b") == ["g:a b"]


def test_title_trigrams_cap_the_source_at_the_first_120_characters() -> None:
    # 120 characters exactly: every trigram is indexed.
    assert title_trigrams("a" * 117 + "bcd") == ["g:aaa", "g:aab", "g:abc", "g:bcd"]
    # The 121st character is beyond the cap.
    assert title_trigrams("a" * 118 + "bcd") == ["g:aaa", "g:aab", "g:abc"]


def test_title_search_terms_keep_word_tokens_first_then_trigrams() -> None:
    terms = title_search_terms("MM-823: post-merge Jira sync")
    words = tokenize_title("MM-823: post-merge Jira sync")
    assert terms[: len(words)] == words
    assert terms[len(words) :] == title_trigrams("MM-823: post-merge Jira sync")
    for gram in ("g:pos", "g:t-m", "g:ira", "g:a s", "g:mm-"):
        assert gram in terms
    assert title_search_terms(None) == []
    assert title_search_terms("!!") == []
    # Titles without word tokens are still searchable by their trigrams.
    assert title_search_terms("日本語") == ["g:日本語"]


def _encoded_mm_title_size(terms: list[str]) -> int:
    payload = encode_typed_search_attribute_value(
        SearchAttributeKey.for_keyword_list("mm_title"), terms
    )
    return len(payload.data)


@pytest.mark.parametrize(
    "title",
    [
        # 300 ASCII characters with many short distinct words.
        " ".join(f"w{i:02d}x" for i in range(60))[:300],
        # 300 non-ASCII characters: the SDK escapes each one as \\uXXXX.
        "".join(chr(0x4E00 + i) for i in range(300)),
        # Astral characters escape to surrogate pairs (12 bytes each).
        "".join(chr(0x1F600 + (i % 64)) for i in range(300)),
        # Quotes and backslashes are escaped too.
        ('"\\' * 150),
    ],
    ids=["ascii", "cjk", "astral", "escaped"],
)
def test_title_search_terms_stay_within_temporal_value_size_limit(title: str) -> None:
    terms = title_search_terms(title)
    size = _encoded_mm_title_size(terms)
    # Temporal's default frontend.searchAttributesSizeOfValueLimit is 2 KiB;
    # the dynamic config in services/temporal/dynamicconfig does not raise it.
    assert size <= MAX_TITLE_SEARCH_TERMS_BYTES < 2048
    assert any(term.startswith("g:") for term in terms)


def test_title_search_terms_keep_full_trigram_prefix_of_long_ascii_title() -> None:
    title = " ".join(f"step{i}" for i in range(60))  # > 300 characters
    assert len(title) > 300
    terms = title_search_terms(title)
    assert [term for term in terms if term.startswith("g:")] == title_trigrams(title)
