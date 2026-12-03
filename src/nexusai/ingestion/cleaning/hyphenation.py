"""Rejoin words split by a line-break hyphen ("signifi-\\ncant" -> "significant").

A join needs all of the following:
  * the hyphen ends a line and the next line starts with a lowercase letter;
  * the hyphenated form ("zero-trust") does not already appear in the document, because a
    compound used elsewhere is evidence the hyphen is real;
  * the joined word appears elsewhere in the document, OR (PDF text only) the head is not an
    acronym, is not in the keep-list, and is at least three letters.
Digits, uppercase heads and common compound prefixes keep their hyphen. Missing a join is
safe; wrongly joining destroys a term.
"""

import re
from collections.abc import Iterable

from nexusai.ingestion.cleaning.config import CleaningConfig

_LINE_BREAK_HYPHEN = re.compile(r"(?<![\w-])([^\W\d_]{2,})-\n([a-z][^\W\d_]*)")
_HYPHENATED_TOKEN = re.compile(r"(?<![\w-])[^\W\d_]+-[^\W\d_]+(?![\w-])")
_WORD = re.compile(r"[^\W\d_]+")


def document_evidence(texts: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """(hyphenated forms, plain words) found anywhere in the document, casefolded."""
    hyphenated: set[str] = set()
    words: set[str] = set()
    for text in texts:
        hyphenated.update(m.casefold() for m in _HYPHENATED_TOKEN.findall(text))
        words.update(m.casefold() for m in _WORD.findall(text))
    return frozenset(hyphenated), frozenset(words)


def _should_join(
    head: str,
    tail: str,
    hyphenated: frozenset[str],
    words: frozenset[str],
    keep_heads: frozenset[str],
    allow_unattested: bool,
) -> bool:
    if f"{head}-{tail}".casefold() in hyphenated:
        return False  # the compound is used elsewhere, so the hyphen is real
    joined = head + tail
    if joined.casefold() in words:
        return True  # strongest evidence: the whole word appears unbroken in this document
    if not allow_unattested:
        return False  # plain text rarely wraps at hyphens, so an unattested join is a guess
    if head.isupper() or head.casefold() in keep_heads:
        return False
    return len(head) >= 3


def join_line_break_hyphens(
    text: str,
    hyphenated: frozenset[str],
    words: frozenset[str],
    config: CleaningConfig,
    *,
    allow_unattested: bool,
) -> tuple[str, list[tuple[str, str]]]:
    """Return the new text and the (before, after) pairs of every join made."""
    joins: list[tuple[str, str]] = []

    def replace(match: re.Match[str]) -> str:
        head, tail = match.group(1), match.group(2)
        if not _should_join(
            head, tail, hyphenated, words, config.hyphen_keep_heads, allow_unattested
        ):
            return match.group(0)
        joins.append((f"{head}-\n{tail}", head + tail))
        return head + tail

    return _LINE_BREAK_HYPHEN.sub(replace, text), joins
