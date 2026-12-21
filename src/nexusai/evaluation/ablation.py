"""Ablation runner (P3-05): the same golden questions through five retrieval configurations.

    python -m nexusai.evaluation.ablation --out-dir eval/reports            # prints the plan only
    python -m nexusai.evaluation.ablation --out-dir eval/reports --yes      # measures (costs money)

Fairness: every configuration searches the SAME collection (the hybrid one) with the same scope,
so differences come from the pipeline stage under test and nothing else.

Honesty rules:
* A rerank failure FAILS the configuration. The answer path falls back to hybrid order, but a
  silent fallback here would report hybrid numbers under a "+rerank" label.
* The multi-query retriever also falls back silently by design (original query only). The wrapper
  below counts those fallbacks so a run in which the model never produced variants is rejected.
* Nothing is written until every configuration has finished, so a failed run leaves no partial
  report that looks complete.

Compression is not a ranking change, so it is measured separately (`compression_stats`). Query
rewriting is not measured: golden v0 has no multi-turn items.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, Protocol

from qdrant_client import QdrantClient

from nexusai.core.config import Settings, get_settings
from nexusai.db.session import create_engine, create_session_factory
from nexusai.evaluation.dataset import GoldenItem, load_golden, retrieval_items
from nexusai.evaluation.live import (
    EvalContext,
    EvaluationError,
    load_eval_context,
    require_section_metadata,
    to_ranked_chunks,
)
from nexusai.evaluation.metrics import RankedChunk, is_relevant
from nexusai.evaluation.runner import Report, evaluate, write_report
from nexusai.ingestion.embeddings import EmbeddingSettings, JinaEmbeddingClient
from nexusai.llm.base import LLMClient, LLMError, LLMResponse
from nexusai.llm.gemini import GeminiClient
from nexusai.observability.budget import configure_provider_budget
from nexusai.rag.compression import compress, estimate_tokens, query_terms
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.hybrid import HybridRetriever
from nexusai.rag.multi_query import MultiQueryRetriever
from nexusai.rag.rerank import JinaReranker, RerankResult, validated_order
from nexusai.rag.scope import RetrievalScope
from nexusai.resilience import configure_resilience

EXIT_REFUSED = 2  # configuration or corpus cannot support a valid measurement; nothing measured
EXIT_FAILED = 3  # a measurement started and then failed; nothing written
DEFAULT_GOLDEN = Path("eval/datasets/golden_v0.jsonl")
DEFAULT_EXPERIMENTS = Path("docs/experiments.md")
EXPERIMENTS_INTRO = "# Experiments\n\nDated measurement results, newest last.\n"
REWRITE_NOTE = (
    "Query rewriting is not in this table: golden v0 has no multi-turn items "
    "(measured in Phase 7 with multi-turn items)."
)


@dataclass(frozen=True)
class ConfigSpec:
    name: str
    mode: Literal["dense", "hybrid"]
    multiquery: bool
    rerank: bool


# Order matters: it is the row order of every report.
SPECS: tuple[ConfigSpec, ...] = (
    ConfigSpec("dense", "dense", multiquery=False, rerank=False),
    ConfigSpec("hybrid", "hybrid", multiquery=False, rerank=False),
    ConfigSpec("hybrid+multiquery", "hybrid", multiquery=True, rerank=False),
    ConfigSpec("hybrid+rerank", "hybrid", multiquery=False, rerank=True),
    ConfigSpec("hybrid+multiquery+rerank", "hybrid", multiquery=True, rerank=True),
)
CONFIG_NAMES: tuple[str, ...] = tuple(spec.name for spec in SPECS)


@dataclass(frozen=True)
class AblationParams:
    pool_k: int = 10
    candidates: int = 30
    n_variants: int = 3
    timeout_s: float = 30.0
    rerank_top_k: int = 8
    token_budget: int = 2000
    embedder: str = "unknown"
    # Free-tier pacing: seconds between model calls, and retries for retryable model errors.
    llm_interval_s: float = 0.0
    llm_retries: int = 0

    def __post_init__(self) -> None:
        if self.pool_k < 1:
            raise ValueError("pool_k must be at least 1")
        if self.candidates < self.pool_k:
            raise ValueError("candidates must be at least pool_k")
        if self.rerank_top_k < 1:
            raise ValueError("rerank_top_k must be at least 1")
        if self.llm_interval_s < 0 or self.llm_retries < 0:
            raise ValueError("llm_interval_s and llm_retries must not be negative")


class ModeSearcher(Protocol):
    def search(
        self, query: str, scope: RetrievalScope, *, top_k: int, mode: Literal["dense", "hybrid"]
    ) -> list[RetrievedChunk]: ...


class Reranker(Protocol):
    def rerank(self, query: str, documents: Sequence[str], *, top_n: int) -> list[RerankResult]: ...


class _FixedMode:
    """Pins the retrieval mode so MultiQueryRetriever (which has no mode argument) can wrap it."""

    def __init__(self, retriever: ModeSearcher, mode: Literal["dense", "hybrid"]) -> None:
        self._retriever = retriever
        self._mode = mode

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        return self._retriever.search(query, scope, top_k=top_k, mode=self._mode)


class _CountingLLM:
    """Counts model calls whose result could not have produced query variants.

    Optionally paces calls (`interval_s` between call starts) and retries retryable model errors
    (rate limit, timeout, server error) up to `retries` times, so a free-tier quota does not turn
    into a failed measurement. A call that still fails after its retries counts as a failure.
    """

    def __init__(
        self,
        inner: LLMClient,
        *,
        interval_s: float = 0.0,
        retries: int = 0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self.model = inner.model
        self.calls = 0
        self.failures = 0
        self._interval_s = interval_s
        self._retries = retries
        self._sleep = sleep
        self._clock = clock
        self._last_start: float | None = None

    def _paced_call(
        self, *, system: str, user: str, json_mode: bool, timeout_s: float
    ) -> LLMResponse:
        for attempt in range(self._retries + 1):
            if self._last_start is not None:
                wait = self._interval_s * (attempt + 1) - (self._clock() - self._last_start)
                if wait > 0:
                    self._sleep(wait)
            self._last_start = self._clock()
            try:
                return self._inner.complete(
                    system=system, user=user, json_mode=json_mode, timeout_s=timeout_s
                )
            except LLMError as exc:
                if not exc.retryable or attempt == self._retries:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        self.calls += 1
        try:
            response = self._paced_call(
                system=system, user=user, json_mode=json_mode, timeout_s=timeout_s
            )
            payload = json.loads(response.text)
            if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
                raise ValueError("no queries list")
        except Exception:
            self.failures += 1
            raise
        return response


class ConfigSearch:
    """One configuration as a `SearchFn`: retrieve, optionally rerank, return the top `pool_k`."""

    def __init__(
        self,
        spec: ConfigSpec,
        *,
        retriever: ModeSearcher,
        context: EvalContext,
        params: AblationParams,
        llm: LLMClient | None = None,
        reranker: Reranker | None = None,
        record: dict[str, list[RetrievedChunk]] | None = None,
    ) -> None:
        if spec.multiquery and llm is None:
            raise ValueError(f"{spec.name} needs an LLM")
        if spec.rerank and reranker is None:
            raise ValueError(f"{spec.name} needs a reranker")
        self._spec = spec
        self._context = context
        self._params = params
        self._reranker = reranker
        self._record = record
        self._llm: _CountingLLM | None = None
        base = _FixedMode(retriever, spec.mode)
        self._backend: _FixedMode | MultiQueryRetriever = base
        if spec.multiquery:
            assert llm is not None
            self._llm = _CountingLLM(
                llm, interval_s=params.llm_interval_s, retries=params.llm_retries
            )
            self._backend = MultiQueryRetriever(
                base, self._llm, n_variants=params.n_variants, timeout_s=params.timeout_s
            )

    @property
    def variant_failures(self) -> int:
        return 0 if self._llm is None else self._llm.failures

    def __call__(self, item: GoldenItem) -> list[RankedChunk]:
        scope = self._context.scope_by_org_name.get(item.organization)
        if scope is None or scope.is_empty:
            return []
        params = self._params
        fetch_k = params.candidates if self._spec.rerank else params.pool_k
        chunks = self._backend.search(item.question, scope, top_k=fetch_k)
        if self._spec.rerank and len(chunks) > 1:
            chunks = self._rerank(item.question, chunks)
        chunks = chunks[: params.pool_k]
        if self._record is not None:
            self._record[item.id] = list(chunks)
        return to_ranked_chunks(chunks, self._context)

    def _rerank(self, question: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
        assert self._reranker is not None
        expected = min(self._params.pool_k, len(chunks))
        try:
            ranked = self._reranker.rerank(question, [c.text for c in chunks], top_n=expected)
            order = validated_order(ranked, count=len(chunks), expected=expected)
        except Exception as exc:  # no fallback: it would make the measurement lie
            raise EvaluationError(
                f"{self._spec.name}: reranking failed ({type(exc).__name__}); "
                "the configuration cannot be measured"
            ) from exc
        return [chunks[i] for i in order]


def build_search_fn(
    spec: ConfigSpec,
    *,
    retriever: ModeSearcher,
    context: EvalContext,
    params: AblationParams,
    llm: LLMClient | None = None,
    reranker: Reranker | None = None,
    record: dict[str, list[RetrievedChunk]] | None = None,
) -> ConfigSearch:
    return ConfigSearch(
        spec,
        retriever=retriever,
        context=context,
        params=params,
        llm=llm,
        reranker=reranker,
        record=record,
    )


# ---------------------------------------------------------------- compression measurement


@dataclass(frozen=True)
class CompressionStats:
    n_questions: int
    mean_tokens_before: float
    mean_tokens_after: float
    n_eligible: int  # questions whose expected-source chunk was in the uncompressed top-k
    n_retained: int  # of those, the expected chunk still has a query term after compression


def compression_stats(
    items: Sequence[GoldenItem],
    chunks_by_item: dict[str, list[RetrievedChunk]],
    context: EvalContext,
    *,
    top_k: int,
    token_budget: int,
) -> CompressionStats:
    """Prompt size with and without compression, and whether the evidence still matches the query.

    Token counts use the same estimate as the compressor (characters / 4, chunk text only).
    A question counts as retained when a chunk that is relevant under the accepted rule is still
    present after compression (the budget may drop it) and shares a query term with the question.
    """
    before_total = after_total = measured = eligible = retained = 0
    for item in retrieval_items(list(items)):
        if item.id not in chunks_by_item:
            continue
        top = chunks_by_item[item.id][:top_k]
        compressed = compress(top, item.question, token_budget=token_budget) if top else []
        measured += 1
        before_total += sum(estimate_tokens(c.text) for c in top)
        after_total += sum(estimate_tokens(c.text) for c in compressed)
        relevant_ids = {
            chunk.point_id
            for chunk, ranked in zip(top, to_ranked_chunks(top, context), strict=True)
            if is_relevant(ranked, item.expected_sources)
        }
        if not relevant_ids:
            continue
        eligible += 1
        terms = query_terms(item.question)
        if any(c.point_id in relevant_ids and terms & query_terms(c.text) for c in compressed):
            retained += 1
    return CompressionStats(
        n_questions=measured,
        mean_tokens_before=before_total / measured if measured else 0.0,
        mean_tokens_after=after_total / measured if measured else 0.0,
        n_eligible=eligible,
        n_retained=retained,
    )


# ---------------------------------------------------------------- orchestration


@dataclass(frozen=True)
class AblationResult:
    reports: list[Report]
    compression: CompressionStats | None


def run_ablation(
    items: Sequence[GoldenItem],
    names: Sequence[str],
    *,
    retriever: ModeSearcher,
    context: EvalContext,
    params: AblationParams,
    llm: LLMClient | None = None,
    reranker: Reranker | None = None,
) -> AblationResult:
    """Measure the named configurations in canonical order. Raises if any of them cannot be."""
    unknown = [n for n in names if n not in CONFIG_NAMES]
    if unknown:
        raise ValueError(f"unknown configuration: {', '.join(unknown)}")
    reports: list[Report] = []
    hybrid_chunks: dict[str, list[RetrievedChunk]] = {}
    for spec in (s for s in SPECS if s.name in names):
        search = build_search_fn(
            spec,
            retriever=retriever,
            context=context,
            params=params,
            llm=llm,
            reranker=reranker,
            record=hybrid_chunks if spec.name == "hybrid" else None,
        )
        report = evaluate(
            items,
            search,
            config=spec.name,
            label="live",
            embedder=params.embedder,
            pool_k=params.pool_k,
        )
        if search.variant_failures:
            raise EvaluationError(
                f"{spec.name}: the model produced no usable query variants "
                f"for {search.variant_failures} question(s); the configuration was not measured"
            )
        reports.append(report)
    compression = None
    if "hybrid" in names:
        compression = compression_stats(
            items,
            hybrid_chunks,
            context,
            top_k=params.rerank_top_k,
            token_budget=params.token_budget,
        )
    return AblationResult(reports, compression)


# ---------------------------------------------------------------- cost guard


@dataclass(frozen=True)
class PlanRow:
    config: str
    embedding_calls: int
    llm_calls: int
    rerank_calls: int


def build_plan(names: Sequence[str], n_questions: int, params: AblationParams) -> list[PlanRow]:
    """Upper bounds: a question whose organization has no readable documents costs nothing."""
    rows: list[PlanRow] = []
    for spec in (s for s in SPECS if s.name in names):
        searches = 1 + (params.n_variants if spec.multiquery else 0)
        rows.append(
            PlanRow(
                config=spec.name,
                embedding_calls=n_questions * searches,
                llm_calls=n_questions if spec.multiquery else 0,
                rerank_calls=n_questions if spec.rerank else 0,
            )
        )
    return rows


def render_plan(rows: Sequence[PlanRow], n_questions: int) -> str:
    lines = [
        f"Ablation plan: {n_questions} scored questions (upper bounds, nothing run yet)",
        f"{'config':<28}{'embedding':>10}{'LLM':>8}{'rerank':>8}",
    ]
    for row in rows:
        lines.append(
            f"{row.config:<28}{row.embedding_calls:>10}{row.llm_calls:>8}{row.rerank_calls:>8}"
        )
    lines.append(
        f"{'total':<28}{sum(r.embedding_calls for r in rows):>10}"
        f"{sum(r.llm_calls for r in rows):>8}{sum(r.rerank_calls for r in rows):>8}"
    )
    return "\n".join(lines)


def preflight(settings: Settings, names: Sequence[str]) -> str | None:
    """A reason the run cannot be valid, or None. Checked before any provider is contacted."""
    specs = [s for s in SPECS if s.name in names]
    if not settings.jina_api_key:
        return "JINA_API_KEY is not set"
    if any(s.multiquery for s in specs) and not settings.gemini_api_key:
        return "GEMINI_API_KEY is not set (needed by the multiquery configurations)"
    if any(s.rerank for s in specs) and not settings.jina_rerank_model:
        return "JINA_RERANK_MODEL is not set (needed by the rerank configurations)"
    return None


# ---------------------------------------------------------------- markdown (pure)


@dataclass(frozen=True)
class RunMeta:
    day: date
    golden: str
    n_questions: int
    pool_k: int
    candidates: int
    collection: str
    embedder: str
    rerank_model: str
    llm_model: str
    git_sha: str
    rerank_top_k: int = 8
    token_budget: int = 2000


def _cell(stat: dict[str, float]) -> str:
    return f"{stat['mean']:.3f} [{stat['ci95_low']:.3f}, {stat['ci95_high']:.3f}]"


def render_results_table(reports: Sequence[Report]) -> str:
    lines = [
        "| Config | P@5 | R@5 | MRR | NDCG@10 | Latency p95 (ms) |",
        "|---|---|---|---|---|---|",
    ]
    for r in reports:
        s = r.summary
        lines.append(
            f"| {r.config} | {_cell(s['precision_at_5'])} | {_cell(s['recall_at_5'])} "
            f"| {_cell(s['mrr'])} | {_cell(s['ndcg_at_10'])} | {s['latency_ms']['p95']:.0f} |"
        )
    return "\n".join(lines)


def render_compression_table(stats: CompressionStats, meta: RunMeta) -> str:
    share = f"{stats.n_retained / stats.n_eligible:.3f}" if stats.n_eligible else "n/a"
    return "\n".join(
        [
            "| Compression (hybrid results) | Without | With |",
            "|---|---|---|",
            f"| Mean estimated prompt tokens, top {meta.rerank_top_k} chunks "
            f"| {stats.mean_tokens_before:.1f} | {stats.mean_tokens_after:.1f} |",
            f"| Questions whose expected chunk keeps a query term "
            f"| - | {share} ({stats.n_retained}/{stats.n_eligible}) |",
        ]
    )


def render_markdown(
    reports: Sequence[Report],
    compression: CompressionStats | None,
    meta: RunMeta,
    *,
    heading_level: int = 1,
) -> str:
    h = "#" * heading_level
    h2 = "#" * (heading_level + 1)
    parts = [f"{h} Ablation {meta.day.isoformat()}", "", render_results_table(reports), ""]
    parts.append(
        "Means with the 95% bootstrap confidence interval in brackets. "
        "Latency is the whole search step for one question, including embedding, model and "
        "rerank calls."
    )
    parts.append("")
    if compression is not None:
        parts += [render_compression_table(compression, meta), ""]
        parts.append(
            f"Compression is not a ranking change, so it is measured on the hybrid results "
            f"(top {meta.rerank_top_k} chunks, token budget {meta.token_budget}). Tokens are "
            "estimated as characters / 4 over chunk text."
        )
        parts.append("")
    parts += [REWRITE_NOTE, "", f"{h2} How measured", ""]
    parts += [
        f"- Golden file: {meta.golden}, {meta.n_questions} scored questions",
        f"- Pool: top {meta.pool_k} chunks per question; rerank candidates: {meta.candidates}",
        f"- Collection (all configs): {meta.collection}",
        f"- Embedder: {meta.embedder}",
        f"- Rerank model: {meta.rerank_model or 'n/a'}",
        f"- LLM (multiquery): {meta.llm_model or 'n/a'}",
        f"- Git SHA: {meta.git_sha}",
        "",
    ]
    return "\n".join(parts)


def append_experiments(path: Path, body: str) -> None:
    """Append a dated section, creating the file with a one-line intro when it is missing."""
    existing = path.read_text(encoding="utf-8") if path.exists() else EXPERIMENTS_INTRO
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing.rstrip("\n") + "\n\n" + body.rstrip("\n") + "\n", encoding="utf-8")


def write_outputs(
    out_dir: Path,
    result: AblationResult,
    meta: RunMeta,
    *,
    experiments: Path,
) -> Path:
    stem = f"ablation-{meta.day.isoformat()}"
    for report in result.reports:
        write_report(report, out_dir / stem / f"{report.config}.json")
    md_path = out_dir / f"{stem}.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_markdown(result.reports, result.compression, meta), encoding="utf-8")
    append_experiments(
        experiments, render_markdown(result.reports, result.compression, meta, heading_level=2)
    )
    return md_path


def git_sha() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out.stdout.strip() or "unknown"


# ---------------------------------------------------------------- live wiring and CLI


@dataclass
class LiveBackend:
    retriever: ModeSearcher
    context: EvalContext
    check_sections: Callable[[], None]
    close: Callable[[], Awaitable[None]]
    llm: LLMClient | None = None
    reranker: Reranker | None = None


LiveFactory = Callable[
    [Settings, Sequence[GoldenItem], Sequence[str], AblationParams], Awaitable[LiveBackend]
]


async def build_live_backend(
    settings: Settings,
    items: Sequence[GoldenItem],
    names: Sequence[str],
    params: AblationParams,
) -> LiveBackend:
    specs = [s for s in SPECS if s.name in names]
    engine = create_engine(settings)
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    embedder = JinaEmbeddingClient(
        EmbeddingSettings(
            api_key=settings.jina_api_key,
            model=settings.jina_embed_model,
            dimensions=settings.jina_embed_dimensions,
            batch_size=settings.jina_embed_batch_size,
            base_url=settings.jina_base_url,
        )
    )
    collection = settings.qdrant_hybrid_collection

    async def close() -> None:
        embedder.close()
        client.close()
        await engine.dispose()

    try:
        async with create_session_factory(engine)() as session:
            context = await load_eval_context(session, {i.organization for i in items})
    except BaseException:
        await close()
        raise
    llm = (
        GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
        if any(s.multiquery for s in specs)
        else None
    )
    reranker = (
        JinaReranker(
            api_key=settings.jina_api_key,
            model=settings.jina_rerank_model,
            base_url=settings.jina_base_url,
            timeout_s=settings.llm_timeout_seconds,
        )
        if any(s.rerank for s in specs)
        else None
    )
    retriever = HybridRetriever(
        client,
        embedder,
        collection_name=collection,
        candidate_limit=max(params.candidates, params.pool_k),
    )
    return LiveBackend(
        retriever=retriever,
        context=context,
        check_sections=lambda: require_section_metadata(client, collection),
        close=close,
        llm=llm,
        reranker=reranker,
    )


def _parse_configs(raw: str) -> list[str]:
    names = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = [n for n in names if n not in CONFIG_NAMES]
    if unknown or not names:
        raise argparse.ArgumentTypeError(
            f"unknown or empty --configs; choose from: {', '.join(CONFIG_NAMES)}"
        )
    return names


def main(
    argv: list[str] | None = None,
    *,
    factory: LiveFactory = build_live_backend,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    parser = argparse.ArgumentParser(description="Retrieval ablation on the golden set.")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--configs", type=_parse_configs, default=list(CONFIG_NAMES))
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument("--pool-k", type=int, default=10)
    parser.add_argument("--candidates", type=int, default=30)
    parser.add_argument("--experiments", type=Path, default=DEFAULT_EXPERIMENTS)
    parser.add_argument("--llm-interval", type=float, default=0.0, help="seconds between calls")
    parser.add_argument("--llm-retries", type=int, default=0, help="retries on retryable errors")
    parser.add_argument("--yes", action="store_true", help="approve the cost and measure")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_provider_budget(settings)  # live runs count against the daily caps too
    configure_resilience(settings)
    names: list[str] = args.configs
    refusal = preflight(settings, names)
    if refusal is not None:
        return _refuse(refusal)
    try:
        params = AblationParams(
            pool_k=args.pool_k,
            candidates=args.candidates,
            n_variants=settings.multi_query_variants,
            timeout_s=settings.llm_timeout_seconds,
            rerank_top_k=settings.rerank_top_k,
            token_budget=settings.context_token_budget,
            embedder=(f"jina:{settings.jina_embed_model}:{settings.jina_embed_dimensions}"),
            llm_interval_s=args.llm_interval,
            llm_retries=args.llm_retries,
        )
        items = load_golden(args.golden)
    except (ValueError, OSError) as exc:
        return _refuse(str(exc))
    n_questions = len(retrieval_items(items))
    if n_questions == 0:
        return _refuse("the golden file has no answerable items with expected sources")

    print(render_plan(build_plan(names, n_questions, params), n_questions))
    if not args.yes:
        print("\nNothing was measured and nothing was written. Re-run with --yes to proceed.")
        return 0
    try:
        return asyncio.run(_run(args, settings, items, names, params, factory, now()))
    except RuntimeError as exc:  # EvaluationError, provider and LLM errors
        print(
            f"Ablation failed: {type(exc).__name__}: {exc}. Nothing was written.", file=sys.stderr
        )
        return EXIT_FAILED


def _refuse(reason: str) -> int:
    print(f"Ablation refused: {reason}. Nothing was measured or written.", file=sys.stderr)
    return EXIT_REFUSED


async def _run(
    args: argparse.Namespace,
    settings: Settings,
    items: Sequence[GoldenItem],
    names: list[str],
    params: AblationParams,
    factory: LiveFactory,
    started: datetime,
) -> int:
    backend = await factory(settings, items, names, params)
    try:
        try:
            backend.check_sections()
        except EvaluationError as exc:
            return _refuse(str(exc))
        result = run_ablation(
            items,
            names,
            retriever=backend.retriever,
            context=backend.context,
            params=params,
            llm=backend.llm,
            reranker=backend.reranker,
        )
    finally:
        await backend.close()
    meta = RunMeta(
        day=started.date(),
        golden=args.golden.name,
        n_questions=len(result.reports[0].questions),
        pool_k=params.pool_k,
        candidates=params.candidates,
        collection=settings.qdrant_hybrid_collection,
        embedder=params.embedder,
        rerank_model=settings.jina_rerank_model if any(n.endswith("rerank") for n in names) else "",
        llm_model=settings.gemini_model if any("multiquery" in n for n in names) else "",
        git_sha=git_sha(),
        rerank_top_k=params.rerank_top_k,
        token_budget=params.token_budget,
    )
    md_path = write_outputs(args.out_dir, result, meta, experiments=args.experiments)
    print(f"wrote {md_path} and {len(result.reports)} report(s); updated {args.experiments}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
