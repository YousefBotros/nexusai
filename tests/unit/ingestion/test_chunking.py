from nexusai.core.constants import FileType
from nexusai.ingestion.chunking import (
    ChunkingConfig,
    RecursiveChunker,
    StructureAwareChunker,
    chunk_document,
)
from nexusai.ingestion.models import ParsedDocument, TableBlock, TextBlock


def test_recursive_chunker_returns_non_empty_bounded_chunks() -> None:
    document = ParsedDocument(
        file_type=FileType.TXT,
        blocks=(TextBlock(text=("A useful sentence about company policy. " * 30), page=2),),
    )
    chunks = RecursiveChunker(ChunkingConfig(chunk_size=180, chunk_overlap=30)).chunk(document)

    assert len(chunks) > 1
    assert all(chunk.text.strip() for chunk in chunks)
    assert all(len(chunk.text) <= 180 for chunk in chunks)
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk.page == 2 for chunk in chunks)


def test_structure_chunker_preserves_heading_and_page_metadata() -> None:
    document = ParsedDocument(
        file_type=FileType.TXT,
        blocks=(
            TextBlock(
                text=(
                    "1. Eligibility\nEmployees may apply after probation.\n\n"
                    "2. Limits\nThe annual limit is 5000 EGP."
                ),
                page=4,
            ),
        ),
    )
    chunks = StructureAwareChunker(ChunkingConfig(chunk_size=180, chunk_overlap=20)).chunk(document)

    assert [chunk.section for chunk in chunks] == ["1. Eligibility", "2. Limits"]
    assert all(chunk.page == 4 for chunk in chunks)
    assert "1. Eligibility" in chunks[0].text
    assert "Employees may apply" in chunks[0].text
    assert "2. Limits" in chunks[1].text
    assert "5000 EGP" in chunks[1].text


def test_csv_table_rows_keep_column_labels() -> None:
    document = ParsedDocument(
        file_type=FileType.CSV,
        blocks=(
            TableBlock(
                columns=("Department", "Limit"),
                rows=(("Finance", "5000"), ("IT", "3000")),
            ),
        ),
    )
    chunks = chunk_document(document)

    assert len(chunks) == 2
    assert "Department: Finance" in chunks[0].text
    assert "Limit: 5000" in chunks[0].text
    assert "Department: IT" in chunks[1].text


def test_structure_chunker_keeps_docx_table_rows_readable() -> None:
    document = ParsedDocument(
        file_type=FileType.DOCX,
        blocks=(TableBlock(rows=(("Policy", "Travel"), ("Approval", "Manager"))),),
    )
    chunks = StructureAwareChunker().chunk(document)

    assert len(chunks) == 2
    assert chunks[0].text == "Policy | Travel"
    assert chunks[1].text == "Approval | Manager"


def test_empty_document_produces_no_chunks() -> None:
    document = ParsedDocument(file_type=FileType.TXT, blocks=())

    assert chunk_document(document) == []


def test_recursive_chunks_keep_overlap_and_source_content() -> None:
    source_words = [f"word{index}" for index in range(100)]
    source = " ".join(source_words)
    document = ParsedDocument(file_type=FileType.TXT, blocks=(TextBlock(text=source),))
    chunks = RecursiveChunker(ChunkingConfig(chunk_size=180, chunk_overlap=30)).chunk(document)

    assert len(chunks) > 1
    for left, right in zip(chunks, chunks[1:], strict=False):
        assert set(left.text.split()) & set(right.text.split())
    combined = " ".join(chunk.text for chunk in chunks)
    assert all(word in combined for word in source_words)


def test_invalid_chunking_configuration_is_rejected() -> None:
    try:
        ChunkingConfig(chunk_size=100, chunk_overlap=100)
    except ValueError as exc:
        assert "smaller" in str(exc)
    else:
        raise AssertionError("expected invalid configuration to be rejected")
