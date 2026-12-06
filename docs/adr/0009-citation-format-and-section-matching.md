# ADR-0009: Citation format, citation verification, and section matching

- **Status:** Accepted
- **Phase:** 3
- **Date:** 2026-12-05

## Context

Answers must cite the documents they rely on, and every citation must be verifiable. Evaluation also
needs a single, stated rule for when a retrieved chunk matches an expected section label. The
golden-set review found that 11 of 41 expected section parts differed from the chunker's labels only
in capitalization, because source headings are uppercase and golden labels are title case. The
evaluator must not change its meaning silently, so the rule is written down here.

## Decision: citation format

Answers render citations as `[Document title, p.X]`. When a chunk has no page, the citation is
`[Document title]`. A page is never invented. Titles come only from database records. If a title is
missing, verification fails rather than guessing.

## Decision: citation verification

1. Generation returns structured output: claims, each with the chunk IDs that support it.
2. Every cited chunk ID must belong to the set retrieved for this answer. Other IDs are rejected and
   recorded.
3. A claim left with no valid citation is dropped and recorded as unsupported.
4. An answer with no remaining claims, or flagged insufficient, is not answerable and must abstain.
5. The model's references are never trusted to name documents. Titles and pages are looked up from
   the retrieved chunks.

## Decision: section matching (one rule for expected and retrieved labels)

A retrieved chunk is relevant to an expected source when its document ID matches and, when the
expected source names a section, the chunk's section matches that section. Both labels pass through
the same normalization before comparison:

1. NFKC normalization.
2. Casefolding.
3. Collapsing all whitespace runs to single spaces, then trimming.

A null section on either side never matches a named section. A source with a null section accepts any
section of its document. The normalization is applied identically to expected labels and retrieved
metadata, so the outcome does not depend on which side carries the odd casing.

Consequence for the golden set: 11 parts that previously counted as misses now match. This is an
intentional change, recorded here and in `docs/reports/section-metadata-investigation.md`, and it
is applied consistently to every metric.

## Consequences

- Section matching is more forgiving about case and whitespace and no more forgiving about anything
  else. Numbering, word changes, and missing sections still fail.
- Golden item G039 is labelled with a null section and its rationale in `reason`. Its only
  answerable source is accepted at document level.
- Citation verification is deterministic. It checks that a citation refers to a retrieved chunk. It
  does not yet check that the claim is entailed by that chunk. Groundedness scoring is a later step
  and is not claimed here.
