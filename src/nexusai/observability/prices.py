"""Versioned provider price table (P8-02).

Prices are in USD per million tokens. A price change adds a new version and makes it CURRENT;
an old version is never edited, because stored costs name the version they were computed with.
Jina bills input tokens only (embedding and rerank), so its output price is 0.

Version 2026-12-21 (unverified, owner to confirm against the providers' billing pages):
- gemini-3.5-flash-lite: $0.30 input, $2.50 output, the standard paid tier. Output includes
  thinking tokens. Several third-party listings agree; Google's own page was not reachable when
  this was written.
- Jina embeddings v3 and reranker v2: $0.05 per 1M tokens, the general rate after the free grant.
  Listings disagree (one gives $0.02 for embeddings).
On the free tiers in use the actual charge is 0; these figures are what the same traffic would
cost on the paid tiers.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    input_per_million: Decimal
    output_per_million: Decimal


# (provider, model) -> price
PRICE_TABLES: dict[str, dict[tuple[str, str], Price]] = {
    "2026-12-21": {
        ("gemini", "gemini-3.5-flash-lite"): Price(Decimal("0.30"), Decimal("2.50")),
        ("jina", "jina-embeddings-v3"): Price(Decimal("0.05"), Decimal("0")),
        ("jina", "jina-reranker-v2-base-multilingual"): Price(Decimal("0.05"), Decimal("0")),
    },
}
CURRENT_PRICE_VERSION = "2026-12-21"


def cost_usd(
    provider: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    version: str = CURRENT_PRICE_VERSION,
) -> Decimal | None:
    """None when the model has no price or the provider reported no token counts: unknown is
    reported as unknown, not as free."""
    price = PRICE_TABLES[version].get((provider, model))
    if price is None or input_tokens is None:
        return None
    cost = Decimal(input_tokens) * price.input_per_million
    cost += Decimal(output_tokens or 0) * price.output_per_million
    return (cost / _MILLION).quantize(Decimal("0.00000001"))
