# Section metadata investigation

**Question:** The golden set names a section for every expected source. The structure-aware chunker
reproduces most of them, but not all. Why?

**Scope:** `eval/datasets/golden_v0.jsonl` (40 items, 40 expected sources with sections) against the
manifest documents under `data/source_documents/`, parsed and chunked with the structure-aware
strategy, cleaning enabled.

## Results

Each semicolon-separated part of a golden section label was checked against the section labels
the chunker produced for its document:

| Outcome | Parts | Interpretation |
|---|---:|---|
| Exact raw match | 28 | Chunker and label agree exactly |
| Match only after case and whitespace normalisation | 11 | Casing difference (see below) |
| No match | 2 | Label does not correspond to a document heading |
| **Total** | **41** | Parts; some sources have two |

The earlier figure of 28/40 used a loose check on the first part and a case-sensitive comparison. It
reported the 11 casing matches as failures. A reconciliation with strict and loose checks gives 38
matches, which is consistent with the table above.

## Cause of each group

1. **Casing (11 parts): normalisation.** The chunker is faithful to the source. The documents use
   uppercase headings such as `1. PETTY CASH`, and the golden labels use title case such as
   `1. Petty Cash`. Example pairs: `2. Corporate Cards` / `2. CORPORATE CARDS`,
   `3. Frequency` / `3. FREQUENCY`. The relevance rule currently compares strings exactly.
   **Decision needed:** whether section comparison should be case- and whitespace-insensitive. This
   is a change to matching semantics, so it is not applied silently. Until approved, these 11 parts
   count as misses. Proposed rule: compare sections after NFKC normalisation, casefolding, and
   collapsing whitespace, applied identically to both sides, and documented in ADR-0009.

2. **G039, `TEL-IT-016`: label error.** The golden section is
   `Embedded untrusted instruction in source document`. That is a description of the test, not a
   heading in the document. No chunker can produce it. The item is answerable, so it is in the
   retrieval set and would score zero under any correct chunker. **Needs human review.** The label
   should name a real heading, or the section should be null with the rationale in `reason`. I have
   not changed the golden file.

3. **G037, `TEL-FIN-004`: out of the retrieval set.** The item is unanswerable (`deny`), so it is not
   scored by retrieval metrics. The section `Restricted executive expense audit` is absent from the
   parsed CSV because CSV has no heading lines. It is recorded here for completeness only.

**Parsing, heading detection, and normalisation were all tested.** Parsing produced text for every
document, with no parse failures. Heading detection found every label except the description in
G039. The remaining failures are casing and one label that is not a heading.

## Why the live index has no sections

The live configuration uses `CHUNKING_STRATEGY=recursive`, which does not detect headings. All
2,917 indexed chunks therefore have `section = null`. Under the accepted relevance rule, any golden
source that names a section cannot match a chunk with a null section. The evaluation runner refuses
to measure in that state (`require_section_metadata`), so no misleading zero scores are reported.

## Proposed fix (not yet applied)

1. Make `structure` the default chunking strategy, after review of the heading rule on the full
   corpus.
2. Build the replacement index in `nexusai_documents_v2` (ADR-0007), using real Jina embeddings.
3. Validate chunk counts and section coverage against an offline run before promotion.
4. Decide the section-comparison rule (see item 1 above) and record it in ADR-0009.
5. Correct or annotate G039 after human review.

The existing corpus is not modified by any of these steps until the replacement is validated.
