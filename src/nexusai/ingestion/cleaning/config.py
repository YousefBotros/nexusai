"""Tunable settings for cleaning. Defaults are conservative: when unsure, keep the text."""

from dataclasses import dataclass, field

# Fragments that are often real words or compound prefixes ("to-income", "zero-trust",
# "well-known"). A line-break hyphen after one of these is kept unless the joined word is
# attested in the document. Missing an entry costs a missed join, never a lost word.
DEFAULT_KEEP_HEADS: frozenset[str] = frozenset(
    {
        # common short words and prepositions
        "a",
        "an",
        "and",
        "as",
        "at",
        "be",
        "by",
        "do",
        "go",
        "if",
        "in",
        "is",
        "it",
        "no",
        "of",
        "on",
        "or",
        "so",
        "to",
        "up",
        "us",
        "we",
        "my",
        "me",
        "he",
        "all",
        "any",
        "few",
        "one",
        "two",
        "six",
        "ten",
        "own",
        "set",
        "get",
        "put",
        "run",
        "cut",
        "let",
        "day",
        "end",
        "key",
        "new",
        "old",
        "top",
        "low",
        "out",
        "off",
        "far",
        "due",
        "per",
        # compound prefixes and modifiers that usually stay hyphenated
        "anti",
        "co",
        "cross",
        "de",
        "e",
        "ex",
        "full",
        "half",
        "high",
        "inter",
        "intra",
        "long",
        "mid",
        "multi",
        "non",
        "over",
        "part",
        "post",
        "pre",
        "re",
        "self",
        "semi",
        "short",
        "sole",
        "state",
        "sub",
        "third",
        "first",
        "second",
        "under",
        "well",
        "zero",
        "real",
        "open",
        "cost",
        "side",
        "time",
        "year",
        "month",
        "week",
        "hand",
        "face",
        "life",
        "head",
        "work",
        "data",
        "plan",
        "risk",
        "level",
        "wide",
        "based",
    }
)


@dataclass(frozen=True)
class CleaningConfig:
    # Running headers/footers (PDF pages only)
    header_footer_window: int = 3  # first/last N non-blank lines of each page are candidates
    header_footer_min_pages: int = 2  # a line must repeat on at least this many pages...
    header_footer_min_page_ratio: float = 0.5  # ...and on at least this share of text pages
    header_footer_max_line_length: int = 120  # long lines are body text, never headers

    # Hyphenation at line breaks
    hyphenation_enabled: bool = True
    hyphen_keep_heads: frozenset[str] = field(default=DEFAULT_KEEP_HEADS)

    def __post_init__(self) -> None:
        if self.header_footer_window < 1:
            raise ValueError("header_footer_window must be >= 1")
        if self.header_footer_min_pages < 1:
            raise ValueError("header_footer_min_pages must be >= 1")
        if not 0 < self.header_footer_min_page_ratio <= 1:
            raise ValueError("header_footer_min_page_ratio must be in (0, 1]")
        if self.header_footer_max_line_length < 1:
            raise ValueError("header_footer_max_line_length must be >= 1")


DEFAULT_CONFIG = CleaningConfig()
