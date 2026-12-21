"""`run`, `report` and `compare` subcommands of `python -m nexusai.evaluation.cli` (P7-02).

`run` without `--yes` prints what it would send to the providers and measures nothing: a full run
makes paid Gemini and Jina calls. A missing key refuses the run instead of substituting fakes.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.config import Settings, get_settings
from nexusai.db.repositories.evaluation import EvalRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.evaluation.answer_eval import (
    EvaluationSetupError,
    ItemOutcome,
    RunSpec,
    git_state,
    run_evaluation,
)
from nexusai.evaluation.calibration import load_calibration, run_calibration
from nexusai.evaluation.calibration import render as render_calibration
from nexusai.evaluation.dataset import GoldenItem, load_golden
from nexusai.evaluation.judge import LlmJudge
from nexusai.evaluation.report import render_comparison, render_run
from nexusai.llm.gemini import GeminiClient
from nexusai.llm.paced import PacedLLM
from nexusai.services.answers import AnswerService, build_answer_service

EXIT_NOT_CONFIGURED = 2
EXIT_REFUSED = 3
DEFAULT_GOLDEN = Path("eval/datasets/golden_v1.jsonl")
DEFAULT_OUT = Path("eval/reports")
DEFAULT_CALIBRATION = Path("eval/datasets/judge_calibration_v1.jsonl")


def _pacing(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--llm-interval", type=float, default=0.0, help="seconds between model calls"
    )
    parser.add_argument(
        "--llm-retries", type=int, default=0, help="retries for rate limits and timeouts"
    )


def _gemini(settings: Settings, model: str, args: argparse.Namespace) -> PacedLLM:
    client = GeminiClient(api_key=settings.gemini_api_key, model=model)
    return PacedLLM(client, interval_s=args.llm_interval, retries=args.llm_retries)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nexusai.evaluation.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="answer and score the golden set; store and report the run")
    run.add_argument("--label", required=True, help="a name for this run, e.g. baseline")
    run.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    run.add_argument("--items", help="comma-separated item ids (default: all)")
    run.add_argument("--category", help="only items of this category")
    run.add_argument("--limit", type=int, help="only the first N selected items")
    run.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    run.add_argument(
        "--compare-to", help="'latest' or a run id: also write a comparison with that run"
    )
    run.add_argument("--judge", action="store_true", help="also grade answers with the LLM judge")
    _pacing(run)
    run.add_argument("--yes", action="store_true", help="make the paid provider calls")

    calibrate = sub.add_parser(
        "calibrate-judge", help="grade the hand-labelled calibration set with the judge"
    )
    calibrate.add_argument("--file", type=Path, default=DEFAULT_CALIBRATION)
    calibrate.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    _pacing(calibrate)
    calibrate.add_argument("--yes", action="store_true", help="make the paid provider calls")

    report = sub.add_parser("report", help="rebuild the markdown report of a stored run")
    report.add_argument("run_id", type=uuid.UUID)
    report.add_argument("--out", type=Path)

    compare = sub.add_parser("compare", help="compare two stored runs")
    compare.add_argument("base", type=uuid.UUID)
    compare.add_argument("new", type=uuid.UUID)
    compare.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str]) -> int:
    args = build_parser().parse_args(list(argv))
    settings = get_settings()
    if args.command == "run":
        return _run(args, settings)
    if args.command == "calibrate-judge":
        return _calibrate(args, settings)
    return asyncio.run(_stored(args, settings))


# --- run ------------------------------------------------------------------------------------


def select_items(
    items: Sequence[GoldenItem],
    *,
    ids: str | None = None,
    category: str | None = None,
    limit: int | None = None,
) -> list[GoldenItem]:
    chosen = list(items)
    if ids:
        wanted = {i.strip() for i in ids.split(",") if i.strip()}
        unknown = wanted - {i.id for i in chosen}
        if unknown:
            raise EvaluationSetupError(f"unknown item ids: {', '.join(sorted(unknown))}")
        chosen = [i for i in chosen if i.id in wanted]
    if category:
        chosen = [i for i in chosen if i.category == category]
    if limit is not None:
        chosen = chosen[:limit]
    return chosen


def plan_calls(
    items: Sequence[GoldenItem], settings: Settings, *, judge: bool = False
) -> dict[str, int]:
    """Upper bounds of the provider calls one run makes (shown before anything is sent)."""
    n = len(items)
    judged = sum(1 for i in items if i.expected_answer) if judge else 0
    follow_ups = sum(1 for i in items if i.history)
    variants = settings.multi_query_variants if settings.multi_query_enabled else 0
    return {
        "gemini_generate": n,
        "gemini_rewrite": follow_ups,
        "gemini_query_variants": n if variants else 0,
        "jina_embed": n * (1 + variants),
        "jina_rerank": n if settings.jina_rerank_model else 0,
        "gemini_judge": judged,
    }


def describe(settings: Settings) -> tuple[dict[str, Any], dict[str, Any]]:
    models = {
        "generator": settings.gemini_model,
        "embedder": f"jina:{settings.jina_embed_model}:{settings.jina_embed_dimensions}",
        "reranker": settings.jina_rerank_model or "none",
        "collection": settings.qdrant_hybrid_collection,
    }
    config = {
        "top_k": settings.rerank_top_k,
        "candidates": settings.rerank_candidates,
        "multi_query": settings.multi_query_enabled,
        "compression": settings.context_compression_enabled,
        "context_token_budget": settings.context_token_budget,
    }
    return models, config


def _run(args: argparse.Namespace, settings: Settings) -> int:
    try:
        items = select_items(
            load_golden(args.golden), ids=args.items, category=args.category, limit=args.limit
        )
    except (ValueError, EvaluationSetupError) as exc:
        print(f"Evaluation refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if not items:
        print("Evaluation refused: no items selected.", file=sys.stderr)
        return EXIT_REFUSED
    calls = plan_calls(items, settings, judge=args.judge)
    print(f"{len(items)} items from {args.golden.name}; provider calls at most:")
    for name, count in calls.items():
        print(f"  {name}: {count}")
    if not args.yes:
        print("Nothing was sent. Re-run with --yes to measure.")
        return 0
    service = None
    if settings.gemini_api_key and settings.jina_api_key:
        generator = _gemini(settings, settings.gemini_model, args)
        service = build_answer_service(settings, llm=generator)
    if service is None:
        print(
            "Evaluation needs GEMINI_API_KEY and JINA_API_KEY. Nothing was measured.",
            file=sys.stderr,
        )
        return EXIT_NOT_CONFIGURED
    models, config = describe(settings)
    judge = None
    if args.judge:
        judge = LlmJudge(_gemini(settings, settings.eval_judge_model, args))
        models["judge"] = judge.model
    spec = RunSpec(
        label=args.label, golden_path=args.golden, config=config, models=models, git_sha=git_state()
    )
    try:
        return asyncio.run(_run_live(settings, service, items, spec, args, judge))
    except EvaluationSetupError as exc:
        print(f"Evaluation refused: {exc}. Nothing was stored.", file=sys.stderr)
        return EXIT_REFUSED


async def _run_live(
    settings: Settings,
    service: AnswerService,
    items: Sequence[GoldenItem],
    spec: RunSpec,
    args: argparse.Namespace,
    judge: LlmJudge | None = None,
) -> int:
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    try:
        run_id = await run_evaluation(
            sessions,
            service,
            items,
            spec,
            judge=judge,
            judge_prompts=judge.prompt_hashes() if judge else None,
            on_item=_progress,
        )
        files = await build_reports(sessions, run_id, compare_to=args.compare_to)
    finally:
        await engine.dispose()
    for path in write_files(args.out_dir, files):
        print(f"wrote {path}")
    return 0


def _progress(outcome: ItemOutcome) -> None:
    print(f"  {outcome.item.id} {outcome.status} {outcome.latency_ms:.0f} ms", flush=True)


async def build_reports(
    sessions: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    compare_to: str | None = None,
) -> dict[str, str]:
    """File name -> markdown: the run's report and, if asked, its comparison."""
    async with sessions() as session:
        repo = EvalRepository(session)
        run = await repo.get(run_id)
        assert run is not None
        results = await repo.results(run_id)
        stamp = f"{datetime.now(UTC):%Y-%m-%d}-{_slug(run.label)}-{str(run_id)[:8]}"
        files = {f"run-{stamp}.md": render_run(run, results)}
        if compare_to:
            base = (
                await repo.latest_completed(exclude=run_id)
                if compare_to == "latest"
                else await repo.get(uuid.UUID(compare_to))
            )
            if base is None:
                raise EvaluationSetupError(f"no run to compare with ({compare_to})")
            comparison = render_comparison(base, await repo.results(base.id), run, results)
            files[f"compare-{stamp}.md"] = comparison
    return files


def write_files(out_dir: Path, files: dict[str, str]) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in files.items():
        path = out_dir / name
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


def _slug(label: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in label.lower()).strip("-")[:40] or "run"


# --- judge calibration ------------------------------------------------------------------------


def _calibrate(args: argparse.Namespace, settings: Settings) -> int:
    samples = load_calibration(args.file)
    print(f"{len(samples)} samples from {args.file.name}; provider calls at most:")
    print(f"  gemini_judge: {len(samples)} ({settings.eval_judge_model})")
    if not args.yes:
        print("Nothing was sent. Re-run with --yes to measure.")
        return 0
    if not settings.gemini_api_key:
        print("Calibration needs GEMINI_API_KEY. Nothing was measured.", file=sys.stderr)
        return EXIT_NOT_CONFIGURED
    judge = LlmJudge(_gemini(settings, settings.eval_judge_model, args))
    judged = run_calibration(samples, judge)
    text = render_calibration(
        judged, judge_model=judge.model, prompt_hash=judge.prompt.sha256, file=args.file.name
    )
    name = f"judge-calibration-{datetime.now(UTC):%Y-%m-%d}-{_slug(judge.model)}.md"
    for path in write_files(args.out_dir, {name: text}):
        print(f"wrote {path}")
    return 0


# --- report / compare -------------------------------------------------------------------------


async def _stored(args: argparse.Namespace, settings: Settings) -> int:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            repo = EvalRepository(session)
            if args.command == "report":
                run = await repo.get(args.run_id)
                if run is None:
                    print(f"No run {args.run_id}.", file=sys.stderr)
                    return EXIT_REFUSED
                text = render_run(run, await repo.results(run.id))
            else:
                base, new = await repo.get(args.base), await repo.get(args.new)
                if base is None or new is None:
                    print("Both runs must exist.", file=sys.stderr)
                    return EXIT_REFUSED
                text = render_comparison(
                    base, await repo.results(base.id), new, await repo.results(new.id)
                )
    finally:
        await engine.dispose()
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0
