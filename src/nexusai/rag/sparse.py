"""Deterministic sparse encoding for lexical retrieval.

Qdrant applies IDF weighting to sparse vectors on the server (Modifier.IDF). This module therefore
produces term frequencies only. The encoding must be identical in every process, so it avoids
Python's randomised hash() and uses a stable BLAKE2b digest to map tokens to indices.

Tokenizer: NFKC normalisation, casefolding, Unicode word characters, a small fixed English stop
list, and a minimum token length of two. Collisions in the 32-bit index space are possible and are
accepted; ADR-0007 records the trade-off and the expected collision rate.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

_TOKEN = re.compile(r"\w+", re.UNICODE)
STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
    }
)
MIN_TOKEN_LENGTH = 2


@dataclass(frozen=True)
class SparseEncoding:
    indices: tuple[int, ...]
    values: tuple[float, ...]

    def is_empty(self) -> bool:
        return not self.indices


def tokenize(text: str) -> list[str]:
    normalised = unicodedata.normalize("NFKC", text).casefold()
    return [
        token
        for token in _TOKEN.findall(normalised)
        if len(token) >= MIN_TOKEN_LENGTH and token not in STOPWORDS
    ]


def token_index(token: str) -> int:
    """Stable 32-bit index for a token. BLAKE2b, never Python's per-process hash()."""
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big")


def encode(text: str) -> SparseEncoding:
    """Term-frequency vector. Empty text yields an empty encoding, which callers must handle."""
    counts = Counter(token_index(token) for token in tokenize(text))
    ordered = sorted(counts.items())
    return SparseEncoding(
        indices=tuple(index for index, _ in ordered),
        values=tuple(float(count) for _, count in ordered),
    )
