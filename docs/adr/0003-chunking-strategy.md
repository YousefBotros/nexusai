# ADR-0003: Recursive and structure-aware chunking

- **Status:** Accepted
- **Phase:** 2
- **Date:** 2026-12-04

## Context
The ingestion pipeline must preserve page provenance and useful document structure while keeping
chunks within a predictable size. One chunking strategy is not optimal for every source format.

## Decision
Provide two deterministic strategies: recursive character-bounded splitting and heading-aware
structure splitting. Defaults are 1200 characters with 150 characters of overlap. Page and source
block provenance are preserved. Section is populated only when a heading is explicitly detected;
otherwise it remains null. Retrieval-quality comparison is deferred until the golden dataset is
available.

## Consequences
The pipeline is deterministic and testable without external services. The current chunk-size
values are a baseline, not a proven optimum; Phase 3 evaluation must compare retrieval metrics.
