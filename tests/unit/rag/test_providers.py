"""Provider clients over mock transports: endpoints, auth, error mapping, output checks."""

from __future__ import annotations

import json

import httpx
import pytest

from nexusai.llm.base import (
    LLMConfigurationError,
    LLMMalformedOutput,
    LLMRateLimited,
    LLMRejected,
    LLMTimeout,
    LLMUnavailable,
)
from nexusai.llm.gemini import GeminiClient
from nexusai.rag.rerank import JinaReranker

KEY = "test-key-value-that-must-not-leak"


def gemini_reply(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 7},
        },
    )


def gemini(handler) -> GeminiClient:  # type: ignore[no-untyped-def]
    return GeminiClient(
        api_key=KEY, model="gemini-2.5-flash", transport=httpx.MockTransport(handler)
    )


def test_gemini_calls_the_documented_endpoint_with_the_key_in_a_header() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        return gemini_reply('{"ok": true}')

    response = gemini(handler).complete(system="sys", user="usr", json_mode=True, timeout_s=5)
    assert seen["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    assert seen["key"] == KEY
    assert seen["body"]["generationConfig"] == {"responseMimeType": "application/json"}
    assert response.text == '{"ok": true}'
    assert response.prompt_tokens == 12 and response.completion_tokens == 7


def test_the_key_never_appears_in_an_error_message() -> None:
    client = gemini(lambda request: httpx.Response(401, json={"error": KEY}))
    with pytest.raises(LLMRejected) as info:
        client.complete(system="s", user="u", json_mode=False, timeout_s=5)
    assert KEY not in str(info.value)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (429, LLMRateLimited),
        (500, LLMUnavailable),
        (503, LLMUnavailable),
        (400, LLMRejected),
        (403, LLMRejected),
    ],
)
def test_gemini_status_codes_map_to_error_classes(status: int, error: type) -> None:
    client = gemini(lambda request: httpx.Response(status, json={}))
    with pytest.raises(error):
        client.complete(system="s", user="u", json_mode=True, timeout_s=5)


def test_gemini_timeouts_are_classified_as_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(LLMTimeout) as info:
        gemini(handler).complete(system="s", user="u", json_mode=True, timeout_s=5)
    assert info.value.retryable


def test_gemini_rejects_an_empty_or_malformed_body() -> None:
    client = gemini(lambda request: httpx.Response(200, json={"candidates": []}))
    with pytest.raises(LLMMalformedOutput):
        client.complete(system="s", user="u", json_mode=True, timeout_s=5)
    empty = gemini(lambda request: gemini_reply("   "))
    with pytest.raises(LLMMalformedOutput):
        empty.complete(system="s", user="u", json_mode=True, timeout_s=5)


def test_gemini_requires_a_key_and_a_model_before_any_request() -> None:
    with pytest.raises(LLMConfigurationError):
        GeminiClient(api_key="", model="gemini-2.5-flash")
    with pytest.raises(LLMConfigurationError):
        GeminiClient(api_key=KEY, model="")


# ---- reranker -----------------------------------------------------------------
def rerank_client(handler, model: str = "configured-model") -> JinaReranker:  # type: ignore[no-untyped-def]
    return JinaReranker(api_key=KEY, model=model, transport=httpx.MockTransport(handler))


def test_reranker_requires_a_configured_model_name() -> None:
    with pytest.raises(LLMConfigurationError, match="JINA_RERANK_MODEL"):
        JinaReranker(api_key=KEY, model="")


def test_reranker_posts_to_the_documented_endpoint_and_sorts_by_score() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.2},
                    {"index": 2, "relevance_score": 0.9},
                    {"index": 1, "relevance_score": 0.5},
                ]
            },
        )

    results = rerank_client(handler).rerank("q", ["a", "b", "c"], top_n=3)
    assert seen["url"] == "https://api.jina.ai/v1/rerank"
    assert seen["auth"] == f"Bearer {KEY}"
    assert [r.index for r in results] == [2, 1, 0]


def test_reranker_makes_no_request_for_no_documents() -> None:
    called = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["n"] += 1
        return httpx.Response(200, json={"results": []})

    assert rerank_client(handler).rerank("q", [], top_n=3) == []
    assert called["n"] == 0


@pytest.mark.parametrize(
    "raw_body",
    [
        '{"results": [{"index": 5, "relevance_score": 0.1}]}',  # out of range
        '{"results": [{"index": 0, "relevance_score": 0.1}, {"index": 0, "relevance_score": 0.2}]}',
        '{"results": [{"index": 0, "relevance_score": NaN}]}',  # non-finite
        '{"results": [{"index": 0, "relevance_score": Infinity}]}',
    ],
)
def test_reranker_rejects_invalid_results(raw_body: str) -> None:
    # Raw bodies: httpx refuses to encode NaN as strict JSON, and a real server must not send it.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=raw_body.encode(), headers={"content-type": "application/json"}
        )

    with pytest.raises(LLMMalformedOutput):
        rerank_client(handler).rerank("q", ["a", "b"], top_n=2)


def test_reranker_failures_are_classified() -> None:
    with pytest.raises(LLMRateLimited):
        rerank_client(lambda r: httpx.Response(429, json={})).rerank("q", ["a"], top_n=1)
    with pytest.raises(LLMUnavailable):
        rerank_client(lambda r: httpx.Response(502, json={})).rerank("q", ["a"], top_n=1)
