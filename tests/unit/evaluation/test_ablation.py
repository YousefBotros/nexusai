"""The ablation runner, offline: fake retriever, model and reranker; no provider, no Qdrant."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import pytest

from nexusai.core.config import Settings, get_settings
from nexusai.evaluation import ablation
from nexusai.evaluation.ablation import (
    AblationParams,
    CompressionStats,
    LiveBackend,
    RunMeta,
    build_plan,
    build_search_fn,
    compression_stats,
    render_markdown,
    run_ablation,
)
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.live import EvalContext, EvaluationError
from nexusai.evaluation.runner import QuestionResult, Report
from nexusai.llm.base import LLMRateLimited, LLMRejected, LLMResponse, LLMTimeout
from nexusai.llm.fake import FakeLLM
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.rerank import RerankResult
from nexusai.rag.scope import RetrievalScope

ORG = uuid.UUID(int=1)
DOC_A, DOC_B, DOC_C = (uuid.UUID(int=n) for n in (10, 11, 12))
EXTERNAL = {DOC_A: "ACB-A", DOC_B: "ACB-B", DOC_C: "ACB-C"}
SCOPE = RetrievalScope(org_id=ORG, user_id=uuid.UUID(int=0), document_ids=frozenset(EXTERNAL))
CONTEXT = EvalContext(
    org_id_by_name={"AcmeBank": ORG},
    external_id_by_document=EXTERNAL,
    scope_by_org_name={"AcmeBank": SCOPE},
)
PARAMS = AblationParams(pool_k=3, candidates=5, n_variants=2, rerank_top_k=2, token_budget=100)


def chunk(n: int, doc: uuid.UUID, text: str = "text", section: str | None = None) -> RetrievedChunk:
    return RetrievedChunk(
        point_id=f"p{n}",
        org_id=ORG,
        document_id=doc,
        document_version_id=uuid.UUID(int=99),
        chunk_index=n,
        page=None,
        section=section,
        text=text,
        score=1.0,
    )


def item(item_id: str, question: str, doc: str) -> GoldenItem:
    return GoldenItem.model_validate(
        {
            "id": item_id,
            "question": question,
            "expected_answer": "a",
            "answerable": True,
            "expected_behavior": "answer",
            "organization": "AcmeBank",
            "department": "HR",
            "expected_sources": [{"document_id": doc, "page": None, "section": None}],
            "tags": [],
        }
    )


class FakeRetriever:
    """Returns a fixed ranking and records every call, so wiring can be asserted."""

    def __init__(self, ranking: list[RetrievedChunk]) -> None:
        self.ranking = ranking
        self.calls: list[tuple[str, int, str]] = []

    def search(
        self, query: str, scope: RetrievalScope, *, top_k: int, mode: Literal["dense", "hybrid"]
    ) -> list[RetrievedChunk]:
        self.calls.append((query, top_k, mode))
        return self.ranking[:top_k]


class FakeReranker:
    def __init__(self, results: list[RerankResult] | Exception) -> None:
        self.results = results
        self.calls: list[tuple[str, list[str], int]] = []

    def rerank(self, query: str, documents: list[str], *, top_n: int) -> list[RerankResult]:
        self.calls.append((query, list(documents), top_n))
        if isinstance(self.results, Exception):
            raise self.results
        return self.results


SPEC = {s.name: s for s in ablation.SPECS}
RANKING = [chunk(i, d, text=f"t{i}") for i, d in enumerate([DOC_A, DOC_B, DOC_C, DOC_A, DOC_B])]
QUESTION = item("Q1", "wire transfer limit", "ACB-A")
VARIANTS = '{"queries": ["transfer cap", "wire limit"]}'


def ids(ranked: list) -> list[str]:  # type: ignore[type-arg]
    return [c.document_id for c in ranked]


# ------------------------------------------------------------------ wiring


def test_dense_config_searches_in_dense_mode_for_pool_k() -> None:
    retriever = FakeRetriever(RANKING)
    search = build_search_fn(SPEC["dense"], retriever=retriever, context=CONTEXT, params=PARAMS)
    assert ids(search(QUESTION)) == ["ACB-A", "ACB-B", "ACB-C"]
    assert retriever.calls == [("wire transfer limit", 3, "dense")]


def test_hybrid_config_searches_in_hybrid_mode_for_pool_k() -> None:
    retriever = FakeRetriever(RANKING)
    search = build_search_fn(SPEC["hybrid"], retriever=retriever, context=CONTEXT, params=PARAMS)
    search(QUESTION)
    assert retriever.calls == [("wire transfer limit", 3, "hybrid")]


def test_multiquery_config_calls_the_model_and_searches_each_variant_in_hybrid_mode() -> None:
    retriever = FakeRetriever(RANKING)
    llm = FakeLLM(lambda system, user: VARIANTS)
    search = build_search_fn(
        SPEC["hybrid+multiquery"], retriever=retriever, context=CONTEXT, params=PARAMS, llm=llm
    )
    search(QUESTION)
    assert len(llm.calls) == 1
    assert [q for q, _, _ in retriever.calls] == [
        "wire transfer limit",
        "transfer cap",
        "wire limit",
    ]
    assert {mode for _, _, mode in retriever.calls} == {"hybrid"}


def test_rerank_config_fetches_candidates_and_returns_the_reranked_order() -> None:
    retriever = FakeRetriever(RANKING)
    reranker = FakeReranker(
        [RerankResult(index=4, score=0.9), RerankResult(index=0, score=0.5), RerankResult(2, 0.1)]
    )
    search = build_search_fn(
        SPEC["hybrid+rerank"],
        retriever=retriever,
        context=CONTEXT,
        params=PARAMS,
        reranker=reranker,
    )
    ranked = search(QUESTION)
    assert retriever.calls == [("wire transfer limit", 5, "hybrid")]  # candidates, not pool_k
    assert reranker.calls == [("wire transfer limit", ["t0", "t1", "t2", "t3", "t4"], 3)]
    assert ids(ranked) == ["ACB-B", "ACB-A", "ACB-C"]  # candidate indexes 4, 0, 2


def test_multiquery_rerank_config_uses_both_the_model_and_the_reranker() -> None:
    retriever = FakeRetriever(RANKING)
    llm = FakeLLM(lambda system, user: VARIANTS)
    reranker = FakeReranker([RerankResult(i, 1.0 - i / 10) for i in range(3)])
    search = build_search_fn(
        SPEC["hybrid+multiquery+rerank"],
        retriever=retriever,
        context=CONTEXT,
        params=PARAMS,
        llm=llm,
        reranker=reranker,
    )
    search(QUESTION)
    assert len(llm.calls) == 1
    assert len(reranker.calls) == 1
    assert {top_k for _, top_k, _ in retriever.calls} == {5}


@pytest.mark.parametrize(
    "bad",
    [
        [RerankResult(0, 0.9), RerankResult(0, 0.8), RerankResult(1, 0.7)],  # duplicate index
        [RerankResult(0, 0.9), RerankResult(9, 0.8), RerankResult(1, 0.7)],  # out of range
        [RerankResult(0, 0.9), RerankResult(1, 0.8)],  # incomplete
        [RerankResult(0, float("nan")), RerankResult(1, 0.8), RerankResult(2, 0.7)],  # not finite
        RuntimeError("rerank provider down"),
    ],
)
def test_an_invalid_or_failed_rerank_raises_instead_of_falling_back(
    bad: list[RerankResult] | Exception,
) -> None:
    search = build_search_fn(
        SPEC["hybrid+rerank"],
        retriever=FakeRetriever(RANKING),
        context=CONTEXT,
        params=PARAMS,
        reranker=FakeReranker(bad),
    )
    with pytest.raises(EvaluationError, match="hybrid\\+rerank"):
        search(QUESTION)


def test_a_multiquery_run_whose_model_never_returns_variants_fails_the_configuration() -> None:
    with pytest.raises(EvaluationError, match="no usable query variants"):
        run_ablation(
            [QUESTION],
            ["hybrid+multiquery"],
            retriever=FakeRetriever(RANKING),
            context=CONTEXT,
            params=PARAMS,
            llm=FakeLLM(lambda system, user: "not json"),
        )


def test_a_question_from_an_organization_without_documents_returns_nothing() -> None:
    empty = EvalContext({"AcmeBank": ORG}, EXTERNAL, {})
    retriever = FakeRetriever(RANKING)
    search = build_search_fn(SPEC["hybrid"], retriever=retriever, context=empty, params=PARAMS)
    assert search(QUESTION) == []
    assert retriever.calls == []


def test_run_ablation_reports_configs_in_canonical_order_and_a_subset_on_request() -> None:
    result = run_ablation(
        [QUESTION],
        ["hybrid", "dense"],  # requested out of order
        retriever=FakeRetriever(RANKING),
        context=CONTEXT,
        params=PARAMS,
    )
    assert [r.config for r in result.reports] == ["dense", "hybrid"]
    assert result.compression is not None  # hybrid was run, so its chunks were recorded


def test_compression_is_skipped_when_hybrid_is_not_selected() -> None:
    result = run_ablation(
        [QUESTION], ["dense"], retriever=FakeRetriever(RANKING), context=CONTEXT, params=PARAMS
    )
    assert result.compression is None


# ------------------------------------------------------------------ compression


def test_compression_stats_on_a_hand_made_example() -> None:
    # Query terms of "What is the wire transfer limit?": wire, transfer, limit.
    wire_text = (
        "Intro sentence about nothing. The wire transfer limit is 5000. Closing remarks here."
    )
    other_text = "Unrelated text only."  # 20 chars -> 5 tokens, kept whole (lead sentence)
    # wire_text: 84 chars -> 21 tokens; compressed to the matching sentence: 32 chars -> 8 tokens.
    q1 = item("Q1", "What is the wire transfer limit?", "ACB-A")
    # Q2's expected chunk shares no term with "refund policy", so it does not survive.
    q2 = item("Q2", "refund policy", "ACB-B")
    chunks = {
        "Q1": [chunk(1, DOC_A, wire_text), chunk(2, DOC_C, other_text)],
        "Q2": [chunk(3, DOC_B, "Nothing relevant.")],  # 17 chars -> 5 tokens
    }
    stats = compression_stats([q1, q2], chunks, CONTEXT, top_k=2, token_budget=100)
    assert stats == CompressionStats(
        n_questions=2,
        mean_tokens_before=(21 + 5 + 5) / 2,
        mean_tokens_after=(8 + 5 + 5) / 2,
        n_eligible=2,
        n_retained=1,
    )


def test_compression_stats_ignore_chunks_below_the_top_k_cut() -> None:
    q = item("Q1", "wire transfer limit", "ACB-A")
    chunks = {"Q1": [chunk(1, DOC_C, "aaaa"), chunk(2, DOC_A, "wire transfer limit")]}
    stats = compression_stats([q], chunks, CONTEXT, top_k=1, token_budget=100)
    assert (stats.n_eligible, stats.n_retained) == (0, 0)  # expected chunk is not in the top 1


# ------------------------------------------------------------------ markdown


def fixed_report(name: str, p5: float, p95: float) -> Report:
    def stat(mean: float) -> dict[str, float]:
        return {"mean": mean, "ci95_low": mean - 0.05, "ci95_high": mean + 0.05}

    return Report(
        config=name,
        label="live",
        embedder="jina:m:8",
        created_at="2026-01-02T00:00:00+00:00",
        questions=[QuestionResult("Q", "AcmeBank", 0, 0, 0, 0, 1.0)],
        summary={
            "precision_at_5": stat(p5),
            "recall_at_5": stat(0.5),
            "mrr": stat(0.25),
            "ndcg_at_10": stat(0.75),
            "latency_ms": {"p50": 1.0, "p95": p95},
        },
    )


META = RunMeta(
    day=date(2026, 1, 2),
    golden="golden_v0.jsonl",
    n_questions=40,
    pool_k=10,
    candidates=30,
    collection="nexusai_documents_v2",
    embedder="jina:jina-embeddings-v3:1024",
    rerank_model="rr-model",
    llm_model="gem",
    git_sha="abc1234",
    rerank_top_k=8,
    token_budget=2000,
)

EXPECTED_MD = """\
# Ablation 2026-01-02

| Config | P@5 | R@5 | MRR | NDCG@10 | Latency p95 (ms) |
|---|---|---|---|---|---|
| dense | 0.200 [0.150, 0.250] | 0.500 [0.450, 0.550] | 0.250 [0.200, 0.300] | 0.750 [0.700, 0.800] | 120 |
| hybrid | 0.300 [0.250, 0.350] | 0.500 [0.450, 0.550] | 0.250 [0.200, 0.300] | 0.750 [0.700, 0.800] | 1235 |

Means with the 95% bootstrap confidence interval in brackets. Latency is the whole search step for one question, including embedding, model and rerank calls.

| Compression (hybrid results) | Without | With |
|---|---|---|
| Mean estimated prompt tokens, top 8 chunks | 400.5 | 210.0 |
| Questions whose expected chunk keeps a query term | - | 0.750 (3/4) |

Compression is not a ranking change, so it is measured on the hybrid results (top 8 chunks, token budget 2000). Tokens are estimated as characters / 4 over chunk text.

Query rewriting is not in this table: golden v0 has no multi-turn items (measured in Phase 7 with multi-turn items).

## How measured

- Golden file: golden_v0.jsonl, 40 scored questions
- Pool: top 10 chunks per question; rerank candidates: 30
- Collection (all configs): nexusai_documents_v2
- Embedder: jina:jina-embeddings-v3:1024
- Rerank model: rr-model
- LLM (multiquery): gem
- Git SHA: abc1234
"""  # noqa: E501 - the expected text is compared verbatim, so its lines cannot be wrapped


def test_markdown_matches_the_expected_text_for_fixed_numbers() -> None:
    reports = [fixed_report("dense", 0.2, 120.4), fixed_report("hybrid", 0.3, 1234.6)]
    stats = CompressionStats(4, 400.5, 210.0, n_eligible=4, n_retained=3)
    assert render_markdown(reports, stats, META) == EXPECTED_MD


def test_markdown_without_compression_omits_that_table_and_keeps_the_rewrite_note() -> None:
    text = render_markdown([fixed_report("dense", 0.2, 1.0)], None, META, heading_level=2)
    assert text.startswith("## Ablation 2026-01-02")
    assert "Compression" not in text
    assert "measured in Phase 7 with multi-turn items" in text


def test_experiments_file_is_created_with_an_intro_then_appended_to(tmp_path: Path) -> None:
    path = tmp_path / "docs" / "experiments.md"
    ablation.append_experiments(path, "## First\n\nbody\n")
    ablation.append_experiments(path, "## Second\n")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Experiments\n\n")
    assert text.index("## First") < text.index("## Second")
    assert text.endswith("## Second\n")


def test_existing_experiments_content_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "experiments.md"
    path.write_text("# Mine\n\nkeep me\n", encoding="utf-8")
    ablation.append_experiments(path, "## New\n")
    assert path.read_text(encoding="utf-8") == "# Mine\n\nkeep me\n\n## New\n"


# ------------------------------------------------------------------ plan and CLI


def test_plan_counts_calls_per_configuration() -> None:
    rows = {r.config: r for r in build_plan(ablation.CONFIG_NAMES, 10, PARAMS)}  # 2 variants
    assert (rows["dense"].embedding_calls, rows["dense"].llm_calls) == (10, 0)
    assert (rows["hybrid+multiquery"].embedding_calls, rows["hybrid+multiquery"].llm_calls) == (
        30,
        10,
    )
    assert rows["hybrid+rerank"].rerank_calls == 10
    assert rows["hybrid+multiquery+rerank"].rerank_calls == 10
    assert rows["hybrid"].rerank_calls == 0


GOLDEN_LINES = [
    item("Q1", "wire transfer limit", "ACB-A"),
    item("Q2", "refund policy", "ACB-B"),
]


@pytest.fixture
def golden(tmp_path: Path) -> Path:
    path = tmp_path / "golden.jsonl"
    path.write_text("\n".join(i.model_dump_json() for i in GOLDEN_LINES), encoding="utf-8")
    return path


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "JINA_API_KEY": "j",
        "GEMINI_API_KEY": "g",
        "JINA_RERANK_MODEL": "rr",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


class Probe:
    """A live-backend factory that records whether it was used."""

    def __init__(self, *, sections_ok: bool = True) -> None:
        self.built = 0
        self.closed = 0
        self.retriever = FakeRetriever(RANKING)
        self.reranker = FakeReranker([RerankResult(i, 1.0 - i / 10) for i in range(5)])
        self.llm = FakeLLM(lambda system, user: VARIANTS)
        self.sections_ok = sections_ok

    async def __call__(
        self,
        settings: Settings,
        items: object,
        names: object,
        params: AblationParams,
    ) -> LiveBackend:
        self.built += 1

        def check() -> None:
            if not self.sections_ok:
                raise EvaluationError("no indexed chunk has section metadata")

        async def close() -> None:
            self.closed += 1

        return LiveBackend(
            retriever=self.retriever,
            context=CONTEXT,
            check_sections=check,
            close=close,
            llm=self.llm,
            reranker=self.reranker,
        )


def run_main(tmp_path: Path, golden: Path, probe: Probe, *extra: str) -> tuple[int, Path, Path]:
    out, exp = tmp_path / "out", tmp_path / "experiments.md"
    argv = ["--out-dir", str(out), "--golden", str(golden), "--experiments", str(exp), *extra]
    fixed = datetime(2026, 3, 4, 12, tzinfo=UTC)
    return ablation.main(argv, factory=probe, now=lambda: fixed), out, exp


def test_without_yes_the_plan_is_printed_and_nothing_is_measured_or_written(
    keys: None, tmp_path: Path, golden: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probe = Probe()
    code, out, exp = run_main(tmp_path, golden, probe)
    assert code == 0
    assert probe.built == 0  # no provider or database was even set up
    assert probe.retriever.calls == [] and probe.llm.calls == [] and probe.reranker.calls == []
    assert not out.exists() and not exp.exists()
    printed = capsys.readouterr().out
    assert "2 scored questions" in printed
    assert "hybrid+multiquery+rerank" in printed
    assert "Nothing was measured" in printed


@pytest.mark.parametrize(
    ("env", "extra"),
    [
        ({"JINA_API_KEY": ""}, ["--yes"]),
        ({"GEMINI_API_KEY": ""}, ["--yes"]),
        ({"JINA_RERANK_MODEL": ""}, ["--yes"]),
        ({"GEMINI_API_KEY": ""}, ["--yes", "--configs", "hybrid+multiquery"]),
        ({"JINA_RERANK_MODEL": ""}, ["--yes", "--configs", "hybrid+rerank"]),
        ({"JINA_API_KEY": ""}, []),  # refused even when only planning
    ],
)
def test_missing_configuration_is_refused_with_exit_2_and_nothing_written(
    keys: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    golden: Path,
    env: dict[str, str],
    extra: list[str],
) -> None:
    set_env(monkeypatch, **env)
    probe = Probe()
    code, out, exp = run_main(tmp_path, golden, probe, *extra)
    assert code == 2
    assert probe.built == 0
    assert not out.exists() and not exp.exists()


def test_a_subset_that_needs_no_gemini_or_rerank_model_runs_without_them(
    keys: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, golden: Path
) -> None:
    set_env(monkeypatch, GEMINI_API_KEY="", JINA_RERANK_MODEL="")
    code, out, _ = run_main(tmp_path, golden, Probe(), "--yes", "--configs", "dense,hybrid")
    assert code == 0
    assert sorted(p.name for p in (out / "ablation-2026-03-04").iterdir()) == [
        "dense.json",
        "hybrid.json",
    ]


def test_missing_section_metadata_is_refused_with_exit_2_and_nothing_written(
    keys: None, tmp_path: Path, golden: Path
) -> None:
    probe = Probe(sections_ok=False)
    code, out, exp = run_main(tmp_path, golden, probe, "--yes")
    assert code == 2
    assert probe.closed == 1  # resources released
    assert probe.retriever.calls == []  # nothing was measured
    assert not out.exists() and not exp.exists()


def test_a_failed_rerank_exits_3_and_leaves_no_partial_reports(
    keys: None, tmp_path: Path, golden: Path
) -> None:
    probe = Probe()
    probe.reranker = FakeReranker(RuntimeError("down"))
    code, out, exp = run_main(tmp_path, golden, probe, "--yes")
    assert code == 3
    assert not out.exists() and not exp.exists()  # dense and hybrid finished first, unwritten


def test_a_full_run_writes_reports_markdown_and_experiments(
    keys: None, tmp_path: Path, golden: Path
) -> None:
    probe = Probe()
    code, out, exp = run_main(tmp_path, golden, probe, "--yes")
    assert code == 0
    day_dir = out / "ablation-2026-03-04"
    assert sorted(p.stem for p in day_dir.iterdir()) == sorted(ablation.CONFIG_NAMES)
    report = json.loads((day_dir / "hybrid+rerank.json").read_text(encoding="utf-8"))
    assert report["config"] == "hybrid+rerank" and report["n_questions"] == 2
    md = (out / "ablation-2026-03-04.md").read_text(encoding="utf-8")
    assert "| hybrid+multiquery+rerank |" in md
    assert "Collection (all configs): nexusai_documents_v2" in md
    experiments = exp.read_text(encoding="utf-8")
    assert experiments.startswith("# Experiments")
    assert "## Ablation 2026-03-04" in experiments
    assert probe.closed == 1


def test_a_pool_larger_than_the_candidates_is_rejected() -> None:
    with pytest.raises(ValueError, match="candidates"):
        AblationParams(pool_k=10, candidates=5)


# ---------------------------------------------------------------- free-tier pacing


class _ScriptedLLM:
    """Raises the scripted errors in order, then answers with valid query variants."""

    model = "scripted"

    def __init__(self, errors: list[Exception]) -> None:
        self._errors = list(errors)
        self.attempts = 0

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        self.attempts += 1
        if self._errors:
            raise self._errors.pop(0)
        return LLMResponse(text=json.dumps({"queries": ["a", "b"]}), model=self.model)


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _paced(inner: _ScriptedLLM, clock: _ManualClock, **kwargs: float) -> ablation._CountingLLM:
    return ablation._CountingLLM(inner, sleep=clock.sleep, clock=clock, **kwargs)  # type: ignore[arg-type]


def _ask(llm: ablation._CountingLLM) -> LLMResponse:
    return llm.complete(system="s", user="u", json_mode=True, timeout_s=1.0)


def test_calls_are_spaced_by_the_interval() -> None:
    clock = _ManualClock()
    llm = _paced(_ScriptedLLM([]), clock, interval_s=5.0)
    _ask(llm)
    clock.now += 2.0
    _ask(llm)
    assert clock.sleeps == [3.0]


def test_a_rate_limit_is_retried_and_the_call_succeeds() -> None:
    clock = _ManualClock()
    inner = _ScriptedLLM([LLMRateLimited("quota")])
    llm = _paced(inner, clock, interval_s=4.0, retries=2)
    _ask(llm)
    assert inner.attempts == 2
    assert llm.failures == 0
    assert clock.sleeps == [8.0]  # backs off further on each retry


def test_a_non_retryable_error_is_not_retried_and_counts_as_a_failure() -> None:
    inner = _ScriptedLLM([LLMRejected("bad request")])
    llm = _paced(inner, _ManualClock(), retries=3)
    with pytest.raises(LLMRejected):
        _ask(llm)
    assert inner.attempts == 1
    assert llm.failures == 1


def test_retries_are_bounded() -> None:
    inner = _ScriptedLLM([LLMTimeout("slow")] * 5)
    llm = _paced(inner, _ManualClock(), retries=2)
    with pytest.raises(LLMTimeout):
        _ask(llm)
    assert inner.attempts == 3
    assert llm.failures == 1
