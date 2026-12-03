import pytest

from nexusai.core.constants import FileType
from nexusai.ingestion import ParsedDocument, TextBlock
from nexusai.ingestion.cleaning import CleaningConfig, clean_document


@pytest.mark.parametrize(
    "kwargs",
    [
        {"header_footer_window": 0},
        {"header_footer_min_pages": 0},
        {"header_footer_min_page_ratio": 0.0},
        {"header_footer_min_page_ratio": 1.5},
        {"header_footer_max_line_length": 0},
    ],
)
def test_invalid_settings_are_rejected_at_construction(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        CleaningConfig(**kwargs)  # type: ignore[arg-type]


def test_long_lines_over_the_limit_are_never_removed() -> None:
    long_banner = "B" * 60  # over a limit of 40
    doc = ParsedDocument(
        file_type=FileType.PDF,
        blocks=(
            TextBlock(text=f"{long_banner}\nbody one", page=1),
            TextBlock(text=f"{long_banner}\nbody two", page=2),
        ),
        page_count=2,
    )
    cleaned = clean_document(doc, CleaningConfig(header_footer_max_line_length=40))
    assert all(long_banner in b.text for b in cleaned.document.blocks)  # type: ignore[union-attr]
    assert not [a for a in cleaned.actions if a.kind.endswith("_removed")]
