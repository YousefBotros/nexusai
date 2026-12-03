"""Character-level normalization. Pure functions, each idempotent.

Text blocks and table cells share character handling. Only text blocks collapse runs of
spaces: table cells keep their internal spacing so identifiers and values are not altered.
"""

import re
import unicodedata

# Presentation ligatures that PDF extraction emits. NFKC would also fold other characters
# (superscripts, full-width forms) that carry meaning in policies, so only these are mapped.
_LIGATURES = str.maketrans(
    {
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "st",
        "\ufb06": "st",
    }
)
_LINE_BREAKS = re.compile(r"\r\n|[\r\u2028\u2029\x0b\x0c\x85]")
# Format characters that carry meaning: zero-width joiner/non-joiner (emoji, Persian, Hindi)
# and bidirectional marks (Arabic, Hebrew). Every other Cf character is removed.
_KEPT_FORMAT_CHARS = frozenset(
    {0x200C, 0x200D, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)}
)
_RUN_OF_SPACES = re.compile(r" {2,}")


def _keep(ch: str) -> bool:
    if ch in "\n\t":
        return True
    category = unicodedata.category(ch)
    if category == "Cc":
        return False  # control characters, including NUL and BEL
    if category == "Cf":
        return ord(ch) in _KEPT_FORMAT_CHARS  # zero-width space, BOM, soft hyphen: removed
    return True


def _unify_spaces(line: str) -> str:
    """Tabs and every Unicode space separator (NBSP, en space, ideographic space) become ' '."""
    return "".join(" " if ch == "\t" or unicodedata.category(ch) == "Zs" else ch for ch in line)


def _base(text: str) -> list[str]:
    text = unicodedata.normalize("NFC", text).translate(_LIGATURES)
    text = _LINE_BREAKS.sub("\n", text)
    text = "".join(ch for ch in text if _keep(ch))
    return text.split("\n")


def normalize_text(text: str) -> str:
    """Normalize a text block. Paragraph breaks (blank lines) are kept; a run of blank lines
    becomes one. Line breaks inside a paragraph are kept as well: joining them would need
    layout evidence this stage does not have."""
    lines = [_RUN_OF_SPACES.sub(" ", _unify_spaces(line)).strip() for line in _base(text)]
    collapsed: list[str] = []
    for line in lines:
        if line == "" and collapsed and collapsed[-1] == "":
            continue
        collapsed.append(line)
    return "\n".join(collapsed).strip("\n")


def normalize_cell(text: str) -> str:
    """Normalize a table cell or CSV header/comment. Grid shape and inner spacing are kept."""
    lines = [_unify_spaces(line).strip() for line in _base(text)]
    return "\n".join(lines).strip()
