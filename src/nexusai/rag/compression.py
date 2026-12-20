"""Deterministic context compression (P3-04): keep each chunk's sentences that match the question.

Off by default (CONTEXT_COMPRESSION_ENABLED). No model is called: relevance is the count of distinct
query terms a sentence contains. Only `text` changes. `point_id`, `document_id`, `page` and
`section` stay as they were, because citation verification looks chunks up by those fields.
"""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Sequence

from nexusai.rag.dense import RetrievedChunk

CHARS_PER_TOKEN = 4

# Only the stop words that would otherwise match almost every sentence. Words shorter than three
# letters are already dropped by the length rule.
STOP_WORDS = frozenset(
    {
        "about",
        "and",
        "are",
        "but",
        "can",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "into",
        "its",
        "not",
        "that",
        "the",
        "their",
        "then",
        "there",
        "this",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "your",
    }
)

# Abbreviations whose trailing period does not end a sentence. Matched case-insensitively, without
# the period.
_ABBREVIATIONS = frozenset({"e.g", "i.e", "no", "approx", "vs", "dr", "mr", "mrs", "ms", "fig"})

# Sentence boundaries, tried in this order at each position:
#   blank: a blank line (newline, optional spaces or tabs, newline). Always a break.
#   list:  a newline before a bullet ("- ", "* ", "• ") or a numbered marker ("2. ", "2) ").
#   punct: sentence-final . ! ? followed by whitespace. Subject to the abbreviation exception.
# A single newline matching none of these stays inside its sentence: source line wraps are not
# sentence breaks. A period inside "5,000.50" or "v1.2" has no whitespace after it, so it never
# splits.
_BOUNDARY = re.compile(
    r"(?P<blank>\n[ \t]*\n\s*)"
    r"|(?P<list>\n(?=[ \t]*(?:[-*•] |\d+[.)] )))"
    r"|(?P<punct>(?<=[.!?])\s+)"
)
_TOKEN = re.compile(r"[^\W_]+")
_LAST_TOKEN = re.compile(r"\S+$")


def query_terms(question: str) -> frozenset[str]:
    """Lowercase letter/digit tokens of at least three characters, minus stop words."""
    return frozenset(
        token
        for token in _TOKEN.findall(question.casefold())
        if len(token) >= 3 and token not in STOP_WORDS
    )


def _ends_with_abbreviation(before: str) -> bool:
    """True when the text before a candidate boundary ends with an abbreviation and its period."""
    found = _LAST_TOKEN.search(before)
    if found is None or not found.group(0).endswith("."):
        return False
    word = found.group(0)[:-1].lstrip("([\"'").casefold()
    return word in _ABBREVIATIONS


def _is_abbreviation_break(text: str, match: re.Match[str]) -> bool:
    """A period after an abbreviation ("e.g. the") is not a sentence end.

    Only the punctuation boundary can be an abbreviation; blank lines and list markers always break.
    """
    if match.lastgroup != "punct":
        return False
    return _ends_with_abbreviation(text[: match.start()])


def split_sentences(text: str) -> list[str]:
    """Split text into sentences, keeping each sentence's characters exactly as they were."""
    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        if _is_abbreviation_break(text, match):
            continue
        sentence = text[start : match.start()].strip()
        if sentence:
            sentences.append(sentence)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _score(sentence: str, terms: frozenset[str]) -> int:
    return len(terms & set(_TOKEN.findall(sentence.casefold())))


def _compress_text(text: str, terms: frozenset[str], max_sentences: int) -> str:
    sentences = split_sentences(text)
    if not sentences:
        return text
    scored = [(index, _score(s, terms)) for index, s in enumerate(sentences)]
    relevant = [(index, score) for index, score in scored if score > 0]
    if not relevant:
        return sentences[0]  # no match: the lead sentence is the best cheap summary
    # Highest scores win; on a tie the earlier sentence wins. Output keeps the original order.
    best = sorted(relevant, key=lambda pair: (-pair[1], pair[0]))[:max_sentences]
    return " ".join(sentences[index] for index, _ in sorted(best))


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def compress(
    chunks: Sequence[RetrievedChunk],
    question: str,
    *,
    token_budget: int,
    max_sentences_per_chunk: int = 4,
) -> list[RetrievedChunk]:
    """Keep each chunk's relevant sentences, then stop at the token budget.

    The budget is applied after compression, in the input order. The first chunk is always kept,
    truncated to the budget if it alone exceeds it.
    """
    if token_budget < 1:
        raise ValueError("token_budget must be at least 1")
    if max_sentences_per_chunk < 1:
        raise ValueError("max_sentences_per_chunk must be at least 1")
    terms = query_terms(question)
    compressed = [
        dataclasses.replace(
            chunk,
            text=_compress_text(chunk.text, terms, max_sentences_per_chunk),
        )
        for chunk in chunks
    ]

    kept: list[RetrievedChunk] = []
    used = 0
    for chunk in compressed:
        cost = _estimate_tokens(chunk.text)
        if used + cost > token_budget:
            if not kept:
                limit = token_budget * CHARS_PER_TOKEN
                kept.append(dataclasses.replace(chunk, text=chunk.text[:limit]))
            break
        kept.append(chunk)
        used += cost
    return kept
