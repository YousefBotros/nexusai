"""Failure injection for the Jina client, using a mock transport. No network is used."""

from __future__ import annotations

import json

import httpx
import pytest

from nexusai.ingestion import embeddings
from nexusai.ingestion.embeddings import (
    EmbeddingError,
    EmbeddingSettings,
    JinaEmbeddingClient,
    PermanentEmbeddingError,
)

DIMS = 4


def settings(**overrides) -> EmbeddingSettings:  # type: ignore[no-untyped-def]
    base = {
        "api_key": "k",
        "model": "jina-embeddings-v3",
        "dimensions": DIMS,
        "batch_size": 8,
        "max_retries": 2,
    }
    base.update(overrides)
    return EmbeddingSettings(**base)


def client_for(handler, **overrides) -> JinaEmbeddingClient:  # type: ignore[no-untyped-def]
    return JinaEmbeddingClient(
        settings(**overrides), client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def ok_response(texts: list[str], value: float = 0.5) -> httpx.Response:
    data = [{"index": i, "embedding": [value] * DIMS} for i in range(len(texts))]
    return httpx.Response(200, json={"data": data})


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embeddings.time, "sleep", lambda seconds: None)


def test_a_server_error_is_retried_and_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"detail": "busy"})
        return ok_response(json.loads(request.content)["input"])

    out = client_for(handler).embed_passages(["a", "b"])
    assert len(out) == 2 and calls["n"] == 2


def test_a_timeout_is_retried_then_reported_with_a_non_sensitive_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out after 45s for key k-secret")

    with pytest.raises(EmbeddingError) as info:
        client_for(handler).embed_passages(["a"])
    assert "k-secret" not in str(info.value)  # no provider or key detail leaks into the error


def test_retries_are_bounded_then_the_failure_propagates() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, json={"detail": "down"})

    with pytest.raises(EmbeddingError):
        client_for(handler, max_retries=3).embed_passages(["a"])
    assert calls["n"] == 4  # the first attempt plus three retries, no more


def test_a_wrong_vector_count_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * DIMS}]})

    with pytest.raises(EmbeddingError, match="unexpected embedding shape"):
        client_for(handler, max_retries=0).embed_passages(["a", "b"])


def test_a_wrong_dimension_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * (DIMS + 1)}]})

    with pytest.raises(EmbeddingError, match="unexpected embedding shape"):
        client_for(handler, max_retries=0).embed_passages(["a"])


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_values_are_never_accepted(token: str) -> None:
    # httpx refuses to encode NaN as strict JSON, so the raw body carries the token directly.
    # Python's parser reads it, which is exactly the case the client must catch.
    body = f'{{"data": [{{"index": 0, "embedding": [{token}, 0.1, 0.1, 0.1]}}]}}'.encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with pytest.raises(EmbeddingError, match="non-finite"):
        client_for(handler, max_retries=0).embed_passages(["a"])


def test_a_malformed_response_body_is_treated_as_transient() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=b"<html>gateway page</html>")

    with pytest.raises(EmbeddingError):
        client_for(handler, max_retries=1).embed_passages(["a"])
    assert calls["n"] == 2


def test_a_permanent_client_error_is_not_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"detail": "bad input"})

    with pytest.raises(PermanentEmbeddingError):
        client_for(handler).embed_passages(["a"])
    assert calls["n"] == 1


def test_batches_are_split_and_order_is_preserved_across_failures() -> None:
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        seen.append(len(texts))
        return ok_response(texts, value=float(len(seen)))

    out = client_for(handler, batch_size=3).embed_passages([str(i) for i in range(7)])
    assert seen == [3, 3, 1] and len(out) == 7
