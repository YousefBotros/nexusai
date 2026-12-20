"""Cleaning pipeline: normalize -> header/footer removal -> hyphenation -> drop empties.

Returns a new ParsedDocument. The input is never mutated, because ParsedDocument is frozen.
Structure (block order, block types, page numbers, table grids, CSV columns) is preserved.
"""

from dataclasses import replace

from nexusai.ingestion.cleaning.config import DEFAULT_CONFIG, CleaningConfig
from nexusai.ingestion.cleaning.headers import strip_running_lines
from nexusai.ingestion.cleaning.hyphenation import document_evidence, join_line_break_hyphens
from nexusai.ingestion.cleaning.normalize import normalize_cell, normalize_text
from nexusai.ingestion.cleaning.report import CleaningAction, CleaningResult
from nexusai.ingestion.errors import EmptyDocumentError
from nexusai.ingestion.models import Block, ParsedDocument, TableBlock, TextBlock


def clean_document(
    document: ParsedDocument, config: CleaningConfig = DEFAULT_CONFIG
) -> CleaningResult:
    actions: list[CleaningAction] = []

    # 1. Character and whitespace normalization, applied to every block.
    blocks: list[Block] = []
    for block in document.blocks:
        if isinstance(block, TextBlock):
            blocks.append(TextBlock(text=normalize_text(block.text), page=block.page))
        else:
            blocks.append(
                TableBlock(
                    rows=tuple(tuple(normalize_cell(c) for c in row) for row in block.rows),
                    columns=(
                        None
                        if block.columns is None
                        else tuple(normalize_cell(c) for c in block.columns)
                    ),
                    page=block.page,
                )
            )

    # 2. Running headers and footers, across PDF pages only.
    paged = [
        (i, b) for i, b in enumerate(blocks) if isinstance(b, TextBlock) and b.page is not None
    ]
    if paged:
        new_pages, removed = strip_running_lines(
            [(b.page, b.text.split("\n")) for _, b in paged if b.page is not None],
            config,
        )
        for (index, _), (_, lines) in zip(paged, new_pages, strict=True):
            original = blocks[index]
            assert isinstance(original, TextBlock)
            blocks[index] = TextBlock(text="\n".join(lines), page=original.page)
        for item in removed:
            actions.append(
                CleaningAction(
                    kind="header_removed" if item.role == "header" else "footer_removed",
                    page=item.page,
                    before=item.text,
                )
            )

    # 3. Hyphenation at line breaks, with evidence drawn from the whole document.
    if config.hyphenation_enabled:
        cells = [c for b in blocks if isinstance(b, TableBlock) for row in b.rows for c in row]
        texts = [b.text for b in blocks if isinstance(b, TextBlock)] + cells
        hyphenated, words = document_evidence(texts)
        for index, block in enumerate(blocks):
            if not isinstance(block, TextBlock):
                continue
            new_text, joins = join_line_break_hyphens(
                block.text, hyphenated, words, config, allow_unattested=block.page is not None
            )
            if joins:
                blocks[index] = TextBlock(text=new_text, page=block.page)
                actions.extend(
                    CleaningAction(kind="hyphen_joined", page=block.page, before=b, after=a)
                    for b, a in joins
                )

    # 4. Drop text blocks that ended up empty, and record their pages as empty.
    final: list[Block] = []
    empty_pages = set(document.empty_pages)
    for block in blocks:
        if isinstance(block, TextBlock) and not block.text.strip():
            actions.append(CleaningAction(kind="block_dropped", page=block.page, before=""))
            if block.page is not None:
                empty_pages.add(block.page)
            continue
        final.append(block)

    # 5. Refuse to return a document with nothing left to index.
    has_content = any(
        (isinstance(b, TextBlock) and b.text.strip())
        or (isinstance(b, TableBlock) and any(c for row in b.rows for c in row))
        for b in final
    )
    if not has_content:
        raise EmptyDocumentError("document has no content left after cleaning")

    cleaned = replace(
        document,
        blocks=tuple(final),
        empty_pages=tuple(sorted(empty_pages)),
        comments=tuple(normalize_cell(c) for c in document.comments),
    )
    return CleaningResult(document=cleaned, actions=tuple(actions))
