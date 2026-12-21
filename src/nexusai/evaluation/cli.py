"""Command-line evaluation runner.

    uv run python -m nexusai.evaluation.cli --out eval/reports/dense.json

Live evaluation requires a Jina key and an indexed corpus with section metadata. Without them the
command exits with an error, writes no report, and measures nothing. It never substitutes fake
embeddings, because those would produce numbers that look like retrieval quality.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from qdrant_client import QdrantClient

from nexusai.core.config import get_settings
from nexusai.db.session import create_engine, create_session_factory
from nexusai.evaluation.dataset import load_golden
from nexusai.evaluation.live import dense_search_fn, load_eval_context, require_section_metadata
from nexusai.evaluation.runner import evaluate, write_report
from nexusai.ingestion.embeddings import EmbeddingSettings, JinaEmbeddingClient
from nexusai.observability.budget import configure_provider_budget
from nexusai.rag.dense import DenseRetriever
from nexusai.resilience import configure_resilience

EXIT_NOT_CONFIGURED = 2
EXIT_REFUSED = 3


SUBCOMMANDS = ("run", "agent-run", "report", "compare", "calibrate-judge", "gate")


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] in SUBCOMMANDS:
        from nexusai.evaluation.run_cli import main as run_main

        return run_main(args_list)
    return dense_main(args_list)


def dense_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate dense retrieval on the golden set.")
    parser.add_argument("--golden", type=Path, default=Path("eval/datasets/golden_v0.jsonl"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pool-k", type=int, default=10)
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_provider_budget(settings)  # live runs count against the daily caps too
    configure_resilience(settings)
    if not settings.jina_api_key:
        print(
            "Live evaluation needs JINA_API_KEY. Nothing was measured and no report was written.",
            file=sys.stderr,
        )
        return EXIT_NOT_CONFIGURED
    try:
        return asyncio.run(_run(args, settings))
    except RuntimeError as exc:  # EvaluationError and provider refusals
        print(f"Evaluation refused: {exc}. No report was written.", file=sys.stderr)
        return EXIT_REFUSED


async def _run(args: argparse.Namespace, settings) -> int:  # type: ignore[no-untyped-def]
    items = load_golden(args.golden)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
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
    try:
        require_section_metadata(client, settings.qdrant_collection)
        async with factory() as session:
            context = await load_eval_context(session, {i.organization for i in items})
        retriever = DenseRetriever(client, embedder, collection_name=settings.qdrant_collection)
        report = evaluate(
            items,
            dense_search_fn(retriever, context, pool_k=args.pool_k),
            config="dense",
            label="live",
            embedder=f"jina:{settings.jina_embed_model}:{settings.jina_embed_dimensions}",
        )
        write_report(report, args.out)
        print(f"wrote {args.out} ({len(report.questions)} questions)")
        for name, value in report.summary.items():
            if "mean" in value:
                low, high = value["ci95_low"], value["ci95_high"]
                print(f"  {name}: {value['mean']:.3f} [{low:.3f}, {high:.3f}]")
        return 0
    finally:
        embedder.close()
        client.close()
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
