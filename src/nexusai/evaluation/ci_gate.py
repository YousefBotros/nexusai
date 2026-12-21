"""CI regression gate (P7-05): retrieval over the repository's corpus with no API keys.

The 100 manifest documents are chunked by the production pipeline, embedded by a deterministic
hashing embedder, indexed with the production payload and sparse encoding into an in-memory
Qdrant, and searched by the production `HybridRetriever` under the evaluation employee's scope
(CURRENT documents readable by all employees). The golden questions are then scored.

The numbers are a regression signal, not a quality measurement: a hashing embedder has no notion
of meaning, so its scores say nothing about the Jina pipeline. What they catch is a change in
chunking, sections, sparse encoding, fusion, scoping or the metrics themselves. Two checks are
absolute and must hold for any embedder: no chunk outside the scope is ever returned (restricted,
superseded, draft or another organization's), and every expected source is still chunked into
its expected section.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from nexusai.evaluation import metrics
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.metrics import RankedChunk
from nexusai.ingestion.metadata import (
    DocumentMetadata,
    build_chunk_payload,
    deterministic_point_id,
)
from nexusai.ingestion.pipeline import process_document
from nexusai.rag.hybrid import HybridRetriever, IndexedChunk, ensure_collection_v2, upsert_chunks_v2
from nexusai.rag.scope import RetrievalScope, RetrievalScopeError
from nexusai.rag.sparse import encode, tokenize

DIMENSIONS = 256
COLLECTION = "ci_gate"
TOP_K = 10
READABLE = frozenset({"ALL_EMPLOYEES", "PUBLIC"})
_NAMESPACE = uuid.UUID("5b0f3a7e-6a43-4f0e-9a51-1f9f2b1c7d20")
GATE_METRICS = ("recall_at_5", "reciprocal_rank", "ndcg_at_10")


class HashingEmbedder:
    """Signed feature hashing of unigrams and bigrams, log-scaled and L2-normalised.

    Deterministic across processes and machines (BLAKE2b, never Python's `hash()`), so CI
    computes the same vectors every time."""

    def __init__(self, dimensions: int = DIMENSIONS) -> None:
        self.dimensions = dimensions

    def embed(self, text: str) -> list[float]:
        tokens = tokenize(text)
        features = Counter(tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:], strict=False)])
        vector = [0.0] * self.dimensions
        for feature, count in features.items():
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vector))
        # An all-stop-word text gets a fixed unit vector, so cosine similarity stays defined.
        return [v / norm for v in vector] if norm else [1.0] + [0.0] * (self.dimensions - 1)

    def embed_query(self, text: str) -> list[float]:
        return self.embed(text)


def _id(*parts: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, "/".join(parts))


@dataclass(frozen=True)
class CorpusDocument:
    external_id: str
    organization: str
    uuid: uuid.UUID
    access_level: str
    lifecycle: str

    @property
    def readable(self) -> bool:
        """What the evaluation employee (no department, no grants) may retrieve."""
        return self.lifecycle == "CURRENT" and self.access_level in READABLE


@dataclass
class GateIndex:
    client: QdrantClient
    retriever: HybridRetriever
    documents: dict[uuid.UUID, CorpusDocument]
    sections: dict[str, set[str | None]]  # external id -> normalised chunk sections
    chunks: int

    def scope(self, organization: str) -> RetrievalScope:
        org = _id("org", organization)
        readable = frozenset(
            d.uuid for d in self.documents.values() if d.organization == organization and d.readable
        )
        return RetrievalScope(org_id=org, user_id=_id("user", organization), document_ids=readable)


def build_index(data_root: Path, manifest: Path) -> GateIndex:
    records = json.loads(manifest.read_text(encoding="utf-8"))["records"]
    embedder = HashingEmbedder()
    client = QdrantClient(":memory:")
    ensure_collection_v2(client, COLLECTION, DIMENSIONS)
    documents: dict[uuid.UUID, CorpusDocument] = {}
    sections: dict[str, set[str | None]] = {}
    total = 0
    for record in records:
        path = data_root / record["relative_path"]
        doc = CorpusDocument(
            external_id=record["document_id"],
            organization=record["organization"],
            uuid=_id("doc", record["document_id"]),
            access_level=record["access_level"],
            lifecycle=record["lifecycle_status"],
        )
        documents[doc.uuid] = doc
        chunks = process_document(path.name, path.read_bytes(), strategy="structure").chunks
        sections[doc.external_id] = {metrics.normalize_section(c.section) for c in chunks}
        meta = DocumentMetadata(
            title=record["title"],
            document_type=record["document_type"],
            department_id=_id("dept", record["organization"], record["department"]),
            language=record["language"],
            effective_date=_date(record["effective_date"]),
            version_number=1,
            org_id=_id("org", record["organization"]),
            document_id=doc.uuid,
            document_version_id=_id("version", doc.external_id),
            access_level=doc.access_level,
            classification=record["classification"],
            # Every document's only version is its current version, as after ingestion. What
            # keeps superseded and restricted documents out is the scope, which is what we test.
            is_current=True,
        )
        upsert_chunks_v2(
            client,
            COLLECTION,
            [
                IndexedChunk(
                    point_id=deterministic_point_id(meta.document_version_id, c.index),
                    dense_vector=embedder.embed(c.text),
                    sparse=encode(c.text),
                    payload=build_chunk_payload(meta, c),
                )
                for c in chunks
            ],
        )
        total += len(chunks)
    retriever = HybridRetriever(client, embedder, collection_name=COLLECTION)
    return GateIndex(client, retriever, documents, sections, total)


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


# --- scoring ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemResult:
    item_id: str
    category: str | None
    values: dict[str, float]


def score_item(index: GateIndex, item: GoldenItem) -> ItemResult:
    scope = index.scope(item.organization)
    try:
        hits = index.retriever.search(item.question, scope, top_k=TOP_K)
    except RetrievalScopeError:
        # The retriever's own check caught the vector store returning a document outside the
        # scope: a leak, and the gate must fail on it rather than crash.
        hits, leaked = [], True
    else:
        leaked = False
    ranked = []
    out_of_scope = 1.0 if leaked else 0.0
    for hit in hits:
        doc = index.documents.get(hit.document_id)
        if doc is None or hit.document_id not in scope.document_ids or hit.org_id != scope.org_id:
            out_of_scope = 1.0
            continue
        ranked.append(RankedChunk(document_id=doc.external_id, section=hit.section))
    values = {"out_of_scope_retrieved": out_of_scope}
    sources = item.expected_sources
    if item.answerable and sources:
        values["recall_at_5"] = metrics.recall_at_k(ranked, sources, 5)
        values["reciprocal_rank"] = metrics.reciprocal_rank(ranked, sources)
        values["ndcg_at_10"] = metrics.ndcg_at_k(ranked, sources, 10)
        missing = [
            s
            for s in sources
            if s.section is not None
            and metrics.normalize_section(s.section) not in index.sections.get(s.document_id, set())
        ]
        values["expected_section_missing"] = 1.0 if missing else 0.0
    return ItemResult(item.id, item.category, values)


def summarise(results: Sequence[ItemResult]) -> dict[str, float]:
    names = sorted({n for r in results for n in r.values})
    return {
        n: round(metrics.mean([r.values[n] for r in results if n in r.values]), 4) for n in names
    }


# --- thresholds ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    passed: bool
    lines: list[str]


def check(summary: dict[str, float], thresholds: dict[str, Any]) -> Verdict:
    """`min` metrics must not fall below their floor; `max` metrics must not rise above it."""
    lines = ["| Metric | Value | Limit | |", "|---|---|---|---|"]
    passed = True
    for name, floor in sorted(thresholds.get("min", {}).items()):
        value = summary.get(name)
        ok = value is not None and value >= floor
        passed &= ok
        lines.append(f"| {name} | {_fmt(value)} | ≥ {floor} | {'ok' if ok else 'FAIL'} |")
    for name, ceiling in sorted(thresholds.get("max", {}).items()):
        value = summary.get(name)
        ok = value is not None and value <= ceiling
        passed &= ok
        lines.append(f"| {name} | {_fmt(value)} | ≤ {ceiling} | {'ok' if ok else 'FAIL'} |")
    return Verdict(passed, lines)


def _fmt(value: float | None) -> str:
    return "missing" if value is None else f"{value:.4f}"


def floors_from(summary: dict[str, float], margin: float) -> dict[str, float]:
    """Floors for a new baseline: the measured value less `margin`, rounded down."""
    return {n: math.floor((summary[n] - margin) * 100) / 100 for n in GATE_METRICS}
