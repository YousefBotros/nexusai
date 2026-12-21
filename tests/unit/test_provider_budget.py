"""Daily provider token caps: checked before a call, charged after it, per provider and day."""

from __future__ import annotations

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from nexusai.core.config import Settings
from nexusai.ingestion.embeddings import (
    EmbeddingSettings,
    JinaEmbeddingClient,
    PermanentEmbeddingError,
)
from nexusai.observability.budget import (
    MemoryCounter,
    ProviderBudget,
    ProviderBudgetExceeded,
    configure_provider_budget,
)


def test_calls_are_refused_once_the_days_tokens_are_used() -> None:
    budget = ProviderBudget(MemoryCounter(), {"jina": 100})

    budget.check("jina")
    budget.charge("jina", 100)

    with pytest.raises(ProviderBudgetExceeded):
        budget.check("jina")


def test_each_provider_has_its_own_cap() -> None:
    budget = ProviderBudget(MemoryCounter(), {"jina": 100, "gemini": 100})
    budget.charge("jina", 500)

    budget.check("gemini")


def test_a_zero_cap_means_no_cap() -> None:
    budget = ProviderBudget(MemoryCounter(), {"gemini": 0})
    budget.charge("gemini", 10**9)

    budget.check("gemini")


def test_the_count_starts_again_each_utc_day() -> None:
    assert ProviderBudget.key("jina", "2026-12-21") != ProviderBudget.key("jina", "2026-12-22")


class Down(MemoryCounter):
    def used(self, key: str) -> int:
        raise RedisConnectionError("down")

    def add(self, key: str, tokens: int) -> None:
        raise RedisConnectionError("down")


def test_an_unreachable_counter_does_not_block_calls() -> None:
    budget = ProviderBudget(Down(), {"jina": 1})

    budget.charge("jina", 5)
    budget.check("jina")


def test_ingestion_past_the_jina_cap_fails_without_retrying_or_calling_jina() -> None:
    calls: list[httpx.Request] = []
    client = JinaEmbeddingClient(
        EmbeddingSettings("k", dimensions=3, max_retries=4),
        httpx.Client(
            transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))
        ),
    )
    budget = configure_provider_budget(
        Settings(_env_file=None, security_state_backend="memory", jina_daily_token_cap=10)
    )
    budget.charge("jina", 10)

    with pytest.raises(PermanentEmbeddingError):
        client.embed_passages(["a chunk"])
    assert calls == []
