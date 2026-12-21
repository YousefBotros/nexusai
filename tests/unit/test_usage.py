"""P8-02: provider calls are collected with their tokens and priced from the versioned table."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import httpx
import pytest

from nexusai.core.logging import log_context
from nexusai.db.models.usage import UsageOperation
from nexusai.ingestion.embeddings import EmbeddingSettings, JinaEmbeddingClient
from nexusai.llm.base import LLMMalformedOutput
from nexusai.llm.gemini import GeminiClient
from nexusai.observability.prices import CURRENT_PRICE_VERSION, PRICE_TABLES, cost_usd
from nexusai.observability.usage import record_usage, totals, usage_ledger
from nexusai.rag.rerank import JinaReranker

MODEL = "gemini-3.5-flash-lite"


def test_cost_is_input_plus_output_at_the_table_price() -> None:
    price = PRICE_TABLES[CURRENT_PRICE_VERSION][("gemini", MODEL)]
    expected = (1000 * price.input_per_million + 200 * price.output_per_million) / 1_000_000

    assert cost_usd("gemini", MODEL, 1000, 200) == expected.quantize(Decimal("0.00000001"))


def test_an_unknown_model_or_missing_counts_have_no_cost_rather_than_zero() -> None:
    assert cost_usd("gemini", "some-future-model", 1000, 200) is None
    assert cost_usd("gemini", MODEL, None, None) is None


async def test_calls_outside_a_ledger_are_not_collected() -> None:
    record_usage("gemini", MODEL, UsageOperation.GENERATE, input_tokens=5, output_tokens=1)
    async with usage_ledger(None) as events:
        pass
    assert events == []


async def test_calls_from_worker_threads_land_in_the_callers_ledger_with_its_ids() -> None:
    def call() -> None:
        record_usage("gemini", MODEL, UsageOperation.GENERATE, input_tokens=10, output_tokens=2)

    with log_context(org_id="org-1", run_id="run-1"):
        async with usage_ledger(None) as events:
            await asyncio.gather(asyncio.to_thread(call), asyncio.to_thread(call))

    assert len(events) == 2
    assert dict(events[0].ids) == {"org_id": "org-1", "run_id": "run-1"}
    assert totals(events).input_tokens == 20


def gemini(usage: dict[str, Any], text: str = '{"ok": true}') -> GeminiClient:
    body = {"candidates": [{"content": {"parts": [{"text": text}]}}], "usageMetadata": usage}
    return GeminiClient(
        api_key="k",
        model=MODEL,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
    )


async def test_gemini_bills_thinking_tokens_as_output() -> None:
    client = gemini({"promptTokenCount": 100, "candidatesTokenCount": 20, "thoughtsTokenCount": 30})
    async with usage_ledger(None) as events:
        response = client.complete(system="s", user="u", json_mode=True, timeout_s=5)

    assert response.completion_tokens == 20  # what the reply holds
    [event] = events
    assert (event.provider, event.model, event.operation) == ("gemini", MODEL, "generate")
    assert (event.input_tokens, event.output_tokens) == (100, 50)  # what is billed


async def test_gemini_token_counts_that_are_not_numbers_are_recorded_as_unknown() -> None:
    client = gemini({"promptTokenCount": "lots", "candidatesTokenCount": -1})
    async with usage_ledger(None) as events:
        client.complete(system="s", user="u", json_mode=True, timeout_s=5)

    assert (events[0].input_tokens, events[0].output_tokens, events[0].cost_usd) == (
        None,
        None,
        None,
    )


async def test_a_rerank_is_billed_even_when_its_rows_are_rejected() -> None:
    body = {"results": [{"index": 9, "relevance_score": 0.5}], "usage": {"total_tokens": 321}}
    reranker = JinaReranker(
        api_key="k",
        model="jina-reranker-v2-base-multilingual",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
    )
    async with usage_ledger(None) as events:
        with pytest.raises(LLMMalformedOutput):
            reranker.rerank("q", ["a", "b"], top_n=2)

    assert [(e.operation, e.input_tokens) for e in events] == [("rerank", 321)]


class _EmbedResponse:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"data": [{"index": 0, "embedding": [1.0, 0.0, 0.0]}], "usage": {"total_tokens": 42}}


class _EmbedClient:
    def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _EmbedResponse:
        return _EmbedResponse()


async def test_embeddings_record_their_tokens() -> None:
    client = JinaEmbeddingClient(
        EmbeddingSettings("k", dimensions=3, max_retries=0),
        client=_EmbedClient(),  # type: ignore[arg-type]
    )
    async with usage_ledger(None) as events:
        client.embed_passages(["text"])

    assert [(e.provider, e.operation, e.input_tokens) for e in events] == [("jina", "embed", 42)]
