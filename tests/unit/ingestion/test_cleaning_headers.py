"""Running headers and footers. Fixtures mirror the synthetic corpus banner layout."""

import pytest

from nexusai.core.constants import FileType
from nexusai.ingestion import ParsedDocument, TextBlock
from nexusai.ingestion.cleaning import CleaningConfig, clean_document
from nexusai.ingestion.cleaning.config import CleaningConfig as Config
from nexusai.ingestion.cleaning.headers import strip_running_lines

BANNER = ["AcmeBank  |  INTERNAL", "ACB-FIN-BUD-026  |  vFinal Page {n}"]


def pdf(pages: list[str], empty_pages: tuple[int, ...] = ()) -> ParsedDocument:
    return ParsedDocument(
        file_type=FileType.PDF,
        blocks=tuple(TextBlock(text=text, page=i) for i, text in enumerate(pages, start=1)),
        page_count=len(pages),
        empty_pages=empty_pages,
    )


def page_with_banner(number: int, body: list[str], footer: str | None = None) -> str:
    lines = [line.format(n=number) for line in BANNER] + body
    if footer is not None:
        lines.append(footer.format(n=number))
    return "\n".join(lines)


def texts(doc: ParsedDocument) -> list[str]:
    return [b.text for b in doc.blocks if isinstance(b, TextBlock)]


def test_banner_repeated_on_every_page_is_removed_and_page_numbers_match() -> None:
    doc = pdf(
        [
            page_with_banner(1, ["1. Purpose", "Body text on page one."]),
            page_with_banner(2, ["2. Scope", "Body text on page two."]),
        ]
    )
    result = clean_document(doc)
    assert texts(result.document) == [
        "1. Purpose\nBody text on page one.",
        "2. Scope\nBody text on page two.",
    ]
    kinds = [a.kind for a in result.actions if a.kind.endswith("removed")]
    assert kinds.count("header_removed") == 4  # two banner lines on each of two pages


def test_page_numbers_and_block_order_are_preserved() -> None:
    doc = pdf([page_with_banner(1, ["a"]), page_with_banner(2, ["b"])])
    cleaned = clean_document(doc).document
    assert [b.page for b in cleaned.blocks] == [1, 2]
    assert cleaned.page_count == 2


def test_single_page_is_never_stripped_because_there_is_no_cross_page_evidence() -> None:
    doc = pdf([page_with_banner(1, ["only page"])])
    # Whitespace is normalized, but the banner itself is not removed.
    assert texts(clean_document(doc).document) == [
        "AcmeBank | INTERNAL\nACB-FIN-BUD-026 | vFinal Page 1\nonly page"
    ]


def test_line_repeated_on_only_one_page_is_kept_like_the_brand_line() -> None:
    # The corpus shows a brand line ("AcmeBank") on page 1 only. One occurrence is not evidence.
    doc = pdf(
        [
            "AcmeBank\n" + page_with_banner(1, ["Cover body."]),
            page_with_banner(2, ["Second page body."]),
        ]
    )
    cleaned = texts(clean_document(doc).document)
    assert cleaned[0].startswith("AcmeBank\n")


def test_footer_pattern_with_page_numbers_is_removed() -> None:
    footer = "ACMEBANK CONFIDENTIAL -- ACB-IT-DRR-002 rev.1.6 pg {n} of ??"
    doc = pdf(
        [
            "Intro text.\n" + footer.format(n=1),
            "More text.\n" + footer.format(n=2),
        ]
    )
    result = clean_document(doc)
    assert texts(result.document) == ["Intro text.", "More text."]
    assert [a.kind for a in result.actions if a.kind == "footer_removed"]


def test_body_line_repeated_in_the_middle_of_pages_is_kept() -> None:
    middle = "Note: see the approval matrix."
    doc = pdf(
        [
            page_with_banner(1, ["Opening.", middle, "More.", "Even more.", "Last words."]),
            page_with_banner(2, ["Other.", middle, "Different.", "Lines.", "End."]),
        ]
    )
    for text in texts(clean_document(doc).document):
        assert middle in text


def test_long_lines_are_never_treated_as_headers() -> None:
    long_line = "x" * 130
    config = CleaningConfig(header_footer_max_line_length=120)
    doc = pdf([long_line + "\nbody one", long_line + "\nbody two"])
    cleaned = clean_document(doc, config).document
    assert all(long_line in text for text in texts(cleaned))


def test_a_repeated_table_header_split_across_footer_and_header_is_kept() -> None:
    # Real corpus shape: "Tier RTO RPO ... target" is a table header in the bottom lines of
    # page 1 and in the top lines of page 2. Its role differs, so it is body content.
    page1 = "\n".join(
        [
            "Opening paragraph one.",
            "Opening paragraph two.",
            "Opening paragraph three.",
            "Body paragraph four.",
            "Tier RTO RPO Availability target",
            "Tier 0 4 hours 15 minutes 99.99%",
        ]
    )
    page2 = "\n".join(
        [
            "Tier RTO RPO Availability target",
            "Tier 1 8 hours 1 hour 99.95%",
            "Continuation paragraph five.",
            "Continuation paragraph six.",
        ]
    )
    doc = pdf([page1, page2])
    cleaned = clean_document(doc).document
    combined = "\n".join(texts(cleaned))
    assert combined.count("Tier RTO RPO Availability target") == 2


def test_a_page_is_never_left_empty_by_header_removal() -> None:
    doc = pdf([page_with_banner(1, []), page_with_banner(2, []), page_with_banner(3, [])])
    result = clean_document(doc)
    assert result.document.blocks  # at least one block survives
    assert all(texts(result.document))


def test_window_bounds_each_pass_and_a_repeated_banner_stack_is_removed_whole() -> None:
    # A two-line banner repeats on every page. With window=1 the first pass removes line A;
    # the next pass sees B at the top, where it repeats too, so the whole stack goes.
    pages = [(1, ["A", "B", "body"]), (2, ["A", "B", "body2"])]
    narrow, _ = strip_running_lines(pages, Config(header_footer_window=1))
    assert narrow[0][1] == ["body"]
    wide, _ = strip_running_lines(pages, Config(header_footer_window=2))
    assert wide[0][1] == ["body"]


def test_a_run_stops_at_the_first_body_line_so_nothing_below_it_is_removed() -> None:
    # "Note" repeats on every page but sits below a body line, so it is never a header.
    pages = [
        (1, ["A", "B", "Opening text.", "Note", "x1", "x2", "x3"]),
        (2, ["A", "B", "Other text.", "Note", "y1", "y2", "y3"]),
    ]
    cleaned, _ = strip_running_lines(pages, Config(header_footer_window=3))
    for _, lines in cleaned:
        assert "Note" in lines
    assert cleaned[0][1][0] == "Opening text."


@pytest.mark.parametrize(
    ("pages_with_banner", "expected_removed"),
    [(3, True), (2, True)],
)
def test_threshold_is_majority_or_minimum_pages(
    pages_with_banner: int, expected_removed: bool
) -> None:
    pages = [
        (i, ["Banner line", f"Body {i}"] if i <= pages_with_banner else [f"Other {i}", "x"])
        for i in range(1, 4)
    ]
    cleaned, removed = strip_running_lines(pages, CleaningConfig())
    assert bool(removed) is expected_removed


def test_idempotent_on_repeated_banners() -> None:
    doc = pdf([page_with_banner(1, ["a"]), page_with_banner(2, ["b"]), page_with_banner(3, ["c"])])
    once = clean_document(doc).document
    twice = clean_document(once)
    assert twice.document == once
    assert twice.actions == ()
