"""Sparse encoding must be deterministic, normalised and well-formed."""

from __future__ import annotations

import subprocess
import sys

from nexusai.rag.sparse import MIN_TOKEN_LENGTH, STOPWORDS, encode, token_index, tokenize


def test_tokenizer_casefolds_and_drops_stopwords_and_short_tokens() -> None:
    assert tokenize("The Annual LEAVE of a manager is 25 days") == [
        "annual",
        "leave",
        "manager",
        "25",
        "days",
    ]


def test_nfkc_normalisation_unifies_compatibility_characters() -> None:
    # Full-width digits and letters normalise to ASCII before tokenising.
    assert tokenize("ＥＸＰＥＮＳＥ ５０００") == ["expense", "5000"]


def test_encoding_counts_term_frequency() -> None:
    enc = encode("leave leave policy")
    counts = dict(zip(enc.indices, enc.values, strict=True))
    assert counts[token_index("leave")] == 2.0
    assert counts[token_index("policy")] == 1.0


def test_indices_are_sorted_and_unique() -> None:
    enc = encode("alpha beta gamma alpha beta")
    assert list(enc.indices) == sorted(set(enc.indices))
    assert len(enc.indices) == len(enc.values)


def test_empty_or_stopword_only_text_yields_an_empty_encoding() -> None:
    assert encode("the a of").is_empty()
    assert encode("").is_empty()


def test_token_index_is_stable_across_processes() -> None:
    # Python's hash() is randomised per process. The index must not be.
    code = "from nexusai.rag.sparse import token_index; print(token_index('travel'))"
    first = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    second = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert first.stdout == second.stdout == f"{token_index('travel')}\n"


def test_indices_fit_in_32_bits() -> None:
    assert all(0 <= token_index(t) < 2**32 for t in ["a1", "expense", "policy", "漢字"])


def test_stopword_and_length_constants_are_as_documented() -> None:
    assert MIN_TOKEN_LENGTH == 2
    assert "the" in STOPWORDS
