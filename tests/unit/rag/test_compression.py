"""Context compression: sentence splitting, relevance, per-chunk cap, token budget, identifiers."""

from __future__ import annotations

import dataclasses
import uuid

import pytest

from nexusai.rag.compression import compress, query_terms, split_sentences
from nexusai.rag.dense import RetrievedChunk


def chunk(text: str, *, point_id: str = "p1", page: int | None = 1) -> RetrievedChunk:
    return RetrievedChunk(
        point_id=point_id,
        org_id=uuid.UUID("00000000-0000-0000-0000-0000000000a1"),
        document_id=uuid.UUID("00000000-0000-0000-0000-0000000000c1"),
        document_version_id=uuid.UUID("00000000-0000-0000-0000-0000000000d1"),
        chunk_index=0,
        page=page,
        section="Travel",
        text=text,
        score=0.5,
    )


def test_numbers_decimals_and_versions_are_not_split() -> None:
    text = "The cap is 5,000.50 EGP. Use v1.2 of the form. Ship it."
    assert split_sentences(text) == [
        "The cap is 5,000.50 EGP.",
        "Use v1.2 of the form.",
        "Ship it.",
    ]


def test_common_abbreviations_do_not_end_a_sentence() -> None:
    text = "Pay by card, e.g. Visa. Read No. 5 first. Budget approx. 3 units, i.e. monthly."
    assert split_sentences(text) == [
        "Pay by card, e.g. Visa.",
        "Read No. 5 first.",
        "Budget approx. 3 units, i.e. monthly.",
    ]


def test_question_and_exclamation_marks_end_sentences() -> None:
    text = "Is it open? Yes! Hours are 9 to 5."
    assert split_sentences(text) == ["Is it open?", "Yes!", "Hours are 9 to 5."]


def test_a_hard_wrapped_line_stays_inside_its_sentence() -> None:
    text = (
        "Employees may take unpaid leave in the same country is\n"
        "permitted for up to 10 working days per year with manager approval."
    )
    assert split_sentences(text) == [text]


def test_a_blank_line_splits_sentences_even_with_spaces_or_tabs_on_it() -> None:
    assert split_sentences("Item one holds\n \t\nItem two holds.") == [
        "Item one holds",
        "Item two holds.",
    ]


def test_bullet_and_numbered_list_lines_start_their_own_sentences() -> None:
    text = "Requirements are:\n- submit the form\n2) attach receipts"
    assert split_sentences(text) == [
        "Requirements are:",
        "- submit the form",
        "2) attach receipts",
    ]


def test_a_heading_underline_does_not_hide_the_sentence_with_the_number() -> None:
    text = "6. EXPENSES\n-----------\nA monthly allowance of $40 is paid."
    assert split_sentences(text) == [
        "6.",
        "EXPENSES\n-----------\nA monthly allowance of $40 is paid.",
    ]


def test_relevant_sentences_are_kept_in_their_original_order() -> None:
    text = "Intro line. The hotel limit is 5000 per night. Parking is free. Another hotel note."
    result = compress([chunk(text)], "What is the hotel limit?", token_budget=1000)
    assert result[0].text == "The hotel limit is 5000 per night. Another hotel note."


def test_the_most_relevant_sentences_are_kept_up_to_the_per_chunk_cap() -> None:
    text = "Alpha here. Beta gamma here. Alpha beta gamma."
    result = compress(
        [chunk(text)],
        "alpha beta gamma",
        token_budget=1000,
        max_sentences_per_chunk=2,
    )
    # Scores: 1, 2, 3. The two highest are kept, and they appear in their original order.
    assert result[0].text == "Beta gamma here. Alpha beta gamma."


def test_when_nothing_matches_only_the_first_sentence_is_kept() -> None:
    text = "Nothing relevant here. Also nothing. Still nothing."
    result = compress([chunk(text)], "budget approval", token_budget=1000)
    assert result[0].text == "Nothing relevant here."


def test_stop_words_do_not_count_as_matches() -> None:
    text = "The office is closed. The fee is 5."
    result = compress([chunk(text)], "What is the fee?", token_budget=1000)
    assert query_terms("What is the fee?") == {"fee"}
    assert result[0].text == "The fee is 5."


def test_identifiers_and_metadata_are_unchanged_and_only_text_changes() -> None:
    original = chunk("Filler. The TRAVEL-POL-7 cap is 300. More filler.", point_id="point-42")
    [result] = compress([original], "travel cap", token_budget=1000)
    assert result.text == "The TRAVEL-POL-7 cap is 300."
    assert dataclasses.replace(result, text=original.text) == original


def test_chunks_are_returned_in_input_order() -> None:
    first = chunk("Budget rules apply. Other text.", point_id="first")
    second = chunk("Budget again. Noise.", point_id="second")
    result = compress([first, second], "budget", token_budget=1000)
    assert [c.point_id for c in result] == ["first", "second"]


def test_the_budget_stops_before_the_first_chunk_that_does_not_fit() -> None:
    # Each text is 39 characters, so 10 tokens. With a budget of 25, two chunks fit and the third
    # would reach 30 tokens.
    text = "word " * 7 + "word"
    chunks = [chunk(text, point_id=f"p{i}") for i in range(3)]
    result = compress(chunks, "word", token_budget=25)
    assert [c.point_id for c in result] == ["p0", "p1"]


def test_the_first_chunk_is_kept_even_when_it_alone_exceeds_the_budget() -> None:
    long_text = "Budget " + "x" * 400
    result = compress([chunk(long_text)], "budget", token_budget=10)
    assert len(result) == 1
    assert len(result[0].text) == 10 * 4


def test_empty_input_returns_an_empty_list() -> None:
    assert compress([], "anything", token_budget=100) == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"token_budget": 0}, "token_budget"),
        ({"token_budget": 10, "max_sentences_per_chunk": 0}, "max_sentences_per_chunk"),
    ],
)
def test_invalid_limits_are_rejected(kwargs: dict[str, int], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        compress([chunk("Text.")], "text", **kwargs)
