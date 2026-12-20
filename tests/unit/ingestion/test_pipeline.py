from tests.unit.ingestion.builders import make_pdf

from nexusai.core.constants import FileType
from nexusai.ingestion import process_document
from nexusai.ingestion.chunking import ChunkingConfig


def test_processing_runs_parse_clean_and_chunk_in_order() -> None:
    content = b"  Travel   policy  \n\nEmployees must retain receipts.  "
    result = process_document("policy.txt", content)

    assert result.document.file_type is FileType.TXT
    assert result.document.blocks[0].text == "Travel policy\n\nEmployees must retain receipts."
    assert result.chunks
    assert "Travel policy" in result.chunks[0].text
    assert result.chunking_strategy == "recursive"
    assert result.cleaning_actions == ()


def test_processing_preserves_pdf_page_provenance() -> None:
    result = process_document("policy.pdf", make_pdf(["First page text", "Second page text"]))

    assert [chunk.page for chunk in result.chunks] == [1, 2]
    assert [chunk.text for chunk in result.chunks] == ["First page text", "Second page text"]


def test_processing_supports_structure_aware_chunking() -> None:
    content = (
        b"POLICY OVERVIEW\nEmployees must follow this policy.\n\n"
        b"ELIGIBILITY\nAll staff are eligible."
    )
    result = process_document(
        "policy.txt",
        content,
        strategy="structure",
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=20),
    )

    assert result.chunking_strategy == "structure"
    assert len(result.chunks) == 2
    assert result.chunks[0].section == "POLICY OVERVIEW"
    assert result.chunks[1].section == "ELIGIBILITY"
    assert "POLICY OVERVIEW" in result.chunks[0].text
    assert "ELIGIBILITY" in result.chunks[1].text
