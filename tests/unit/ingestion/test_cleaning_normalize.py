import pytest

from nexusai.ingestion.cleaning import normalize_cell, normalize_text


def test_line_endings_are_unified() -> None:
    assert normalize_text("one\r\ntwo\rthree\u2028four") == "one\ntwo\nthree\nfour"


def test_tabs_and_unicode_spaces_become_single_spaces() -> None:
    assert normalize_text("a\tb\u00a0c\u2003d") == "a b c d"


def test_runs_of_spaces_collapse_in_text_blocks() -> None:
    assert normalize_text("Dailylimit      500   EUR") == "Dailylimit 500 EUR"


def test_leading_and_trailing_whitespace_is_trimmed_per_line() -> None:
    assert normalize_text("   indented line   \n\t next  ") == "indented line\nnext"


def test_paragraph_breaks_are_kept_and_runs_of_blank_lines_collapse() -> None:
    text = "First paragraph.\n\n\n\nSecond paragraph."
    assert normalize_text(text) == "First paragraph.\n\nSecond paragraph."


def test_single_line_breaks_inside_a_paragraph_are_kept() -> None:
    # Joining wrapped lines needs layout evidence this stage does not have.
    assert normalize_text("line one\nline two") == "line one\nline two"


def test_leading_and_trailing_blank_lines_are_removed() -> None:
    assert normalize_text("\n\n  body  \n\n") == "body"


@pytest.mark.parametrize("control", ["\x00", "\x07", "\x1b", "\x7f", "\x0e"])
def test_control_characters_are_removed(control: str) -> None:
    assert normalize_text(f"before{control}after") == "beforeafter"


@pytest.mark.parametrize("invisible", ["\u200b", "\ufeff", "\u00ad", "\u2060"])
def test_invisible_format_characters_are_removed(invisible: str) -> None:
    # Zero-width space, byte-order mark, soft hyphen and word joiner carry no meaning in text.
    assert normalize_text(f"ex{invisible}ample") == "example"


def test_zero_width_joiner_in_emoji_sequence_is_kept() -> None:
    family = "\U0001f468\u200d\U0001f469"  # man, ZWJ, woman
    assert normalize_text(family) == family


def test_bidi_marks_for_right_to_left_text_are_kept() -> None:
    text = "\u200fהמסמך"  # right-to-left mark before Hebrew
    assert normalize_text(text) == text


def test_unicode_is_composed_to_nfc() -> None:
    decomposed = "Cafe\u0301"  # e followed by combining acute
    assert normalize_text(decomposed) == "Caf\u00e9"


def test_pdf_ligatures_are_expanded() -> None:
    assert normalize_text("\ufb01nal \ufb02oor o\ufb03ce") == "final floor office"


def test_superscripts_and_fullwidth_forms_are_not_folded() -> None:
    # NFKC would change these; policy text can rely on them, so only NFC and ligatures apply.
    assert normalize_text("m\u00b2 and \uff21") == "m\u00b2 and \uff21"


def test_replacement_character_is_kept_so_decoding_damage_stays_visible() -> None:
    assert normalize_text("bad \ufffd byte") == "bad \ufffd byte"


def test_table_cells_keep_inner_spacing_and_internal_newlines() -> None:
    # Inner spacing is kept; each line's outer edges are trimmed.
    assert normalize_cell("  Monthly   limit \n second line  ") == "Monthly   limit\nsecond line"


def test_table_cells_convert_tabs_and_nbsp_but_keep_structure() -> None:
    assert normalize_cell("ACB\u00a0FIN\t01") == "ACB FIN 01"


def test_empty_cell_stays_empty() -> None:
    assert normalize_cell("   \u200b  ") == ""


@pytest.mark.parametrize(
    "raw",
    [
        "A\r\nB\u00a0\u00a0C\n\n\n\nD",
        "  \u200bcafe\u0301   ﬁnal \t",
        "x\x00y\x1b\n\n\n z",
    ],
)
def test_text_normalization_is_idempotent(raw: str) -> None:
    once = normalize_text(raw)
    assert normalize_text(once) == once


@pytest.mark.parametrize("raw", ["Monthly  limit\n\n  Q4 ", "ﬁnal\u200b\x07 value"])
def test_cell_normalization_is_idempotent(raw: str) -> None:
    once = normalize_cell(raw)
    assert normalize_cell(once) == once
