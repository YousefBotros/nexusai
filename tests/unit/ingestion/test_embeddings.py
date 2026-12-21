from typing import Any

import httpx
import pytest

from nexusai.ingestion.embeddings import (
    EmbeddingError,
    EmbeddingSettings,
    JinaEmbeddingClient,
    PermanentEmbeddingError,
)


class FakeResponse:
    status_code = 200

    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"data": self.data}


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
        self.calls.append(json)
        return FakeResponse(
            [
                {"index": index, "embedding": [float(index), 0.0, 1.0]}
                for index, _ in enumerate(json["input"])
            ]
        )


def test_embeddings_are_batched_and_ordered() -> None:
    fake = FakeClient()
    client = JinaEmbeddingClient(
        EmbeddingSettings("test-key", dimensions=3, batch_size=2, max_retries=0),
        client=fake,  # type: ignore[arg-type]
    )
    vectors = client.embed_passages(["a", "b", "c"])
    assert vectors == [[0.0, 0.0, 1.0], [1.0, 0.0, 1.0], [0.0, 0.0, 1.0]]
    assert [len(call["input"]) for call in fake.calls] == [2, 1]
    assert all(call["task"] == "retrieval.passage" for call in fake.calls)


def test_empty_embedding_input_does_not_call_provider() -> None:
    fake = FakeClient()
    client = JinaEmbeddingClient(
        EmbeddingSettings("test-key", dimensions=3),
        client=fake,  # type: ignore[arg-type]
    )
    assert client.embed_passages([]) == []
    assert fake.calls == []


def test_rate_limit_is_retried_with_a_bounded_number_of_attempts(monkeypatch) -> None:
    class RateLimitedResponse(FakeResponse):
        status_code = 429

        def raise_for_status(self) -> None:
            raise httpx.HTTPStatusError(
                "rate limited",
                request=httpx.Request("POST", "https://api.jina.ai"),
                response=httpx.Response(429),
            )

    class RetryingClient(FakeClient):
        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            self.calls.append(json)
            if len(self.calls) < 3:
                return RateLimitedResponse([])
            return FakeResponse([{"index": 0, "embedding": [0.0, 1.0, 2.0]}])

    monkeypatch.setattr("nexusai.ingestion.embeddings.time.sleep", lambda _: None)
    fake = RetryingClient()
    client = JinaEmbeddingClient(
        EmbeddingSettings("test-key", dimensions=3, max_retries=2),
        client=fake,  # type: ignore[arg-type]
    )
    assert client.embed_passages(["retry me"]) == [[0.0, 1.0, 2.0]]
    assert len(fake.calls) == 3


def test_authentication_error_is_not_retried() -> None:
    class UnauthorizedResponse(FakeResponse):
        status_code = 401

    class UnauthorizedClient(FakeClient):
        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            self.calls.append(json)
            return UnauthorizedResponse([])

    fake = UnauthorizedClient()
    client = JinaEmbeddingClient(
        EmbeddingSettings("bad-key", dimensions=3, max_retries=3),
        client=fake,  # type: ignore[arg-type]
    )
    try:
        client.embed_passages(["do not retry authentication errors"])
    except PermanentEmbeddingError:
        pass
    else:
        raise AssertionError("expected a permanent provider error")
    assert len(fake.calls) == 1


def test_a_malformed_response_is_retried_and_then_reported(monkeypatch) -> None:
    """A reply with the wrong shape is transient (P9-01): retried, then an EmbeddingError."""

    class MalformedClient(FakeClient):
        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            self.calls.append(json)
            return FakeResponse([{"index": 0, "embedding": [0.0]}])  # 1 value, 3 expected

    monkeypatch.setattr("nexusai.ingestion.embeddings.time.sleep", lambda _: None)
    fake = MalformedClient()
    client = JinaEmbeddingClient(
        EmbeddingSettings("test-key", dimensions=3, max_retries=2),
        client=fake,  # type: ignore[arg-type]
    )

    with pytest.raises(EmbeddingError) as raised:
        client.embed_passages(["a"])

    assert not isinstance(raised.value, PermanentEmbeddingError)
    assert len(fake.calls) == 3
