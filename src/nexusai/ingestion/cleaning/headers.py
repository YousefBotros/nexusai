"""Conservative removal of running headers and footers repeated across PDF pages.

Rules, applied per page to the non-blank lines:
  * A line is a header candidate if it is among the first `header_footer_window` lines, and a
    footer candidate if it is among the last. A line in both is a header in the top half of
    the page and a footer in the bottom half. Roles are therefore stable across pages.
  * A candidate qualifies when its text, with page-number markers normalized ("Page 1" and
    "Page 2" match), appears in the same role on at least `header_footer_min_pages` pages AND
    on at least `header_footer_min_page_ratio` of the pages that have text. It must also be at
    most `header_footer_max_line_length` characters long.
  * Removal is contiguous only. A header run starts at the top of the page and stops at the
    first line that does not qualify; footers work the same way from the bottom. So a body line
    that moves into the window once banners are gone cannot be removed on that account.
  * A page is never left without text.

Removal repeats until nothing changes. Because the rule is applied to its own output until it
is stable, cleaning already-cleaned output changes nothing.
"""

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from nexusai.ingestion.cleaning.config import CleaningConfig

Role = Literal["header", "footer"]

# Only page-number markers are normalized, so that "Page 1" and "Page 2" match. Other numbers
# (document IDs, versions, item numbers) are compared exactly.
# A marker counts only when it stands as a unit: at the end of the line or followed by "of".
# "see page 3 for details" is body text and keeps its number.
_PAGE_MARKER = re.compile(r"\b(page|pg)\.?\s*\d+(?=\s+of\b|\s*$)", re.IGNORECASE)
_LONE_NUMBER = re.compile(r"^\d+$")
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class RemovedLine:
    page: int
    text: str
    role: Role


def _key(line: str) -> str:
    text = _PAGE_MARKER.sub(lambda m: f"{m.group(1)} #", line)
    text = _LONE_NUMBER.sub("#", text.strip())
    return _SPACES.sub(" ", text.casefold()).strip()


def _ranked_roles(lines: list[str], window: int) -> list[tuple[int, Role]]:
    """(line index, role) for each non-blank line inside a header or footer window, in order."""
    nonblank = [i for i, line in enumerate(lines) if line]
    n = len(nonblank)
    result: list[tuple[int, Role]] = []
    for rank, index in enumerate(nonblank):
        in_top = rank < window
        in_bottom = rank >= n - window
        if in_top and in_bottom:
            role: Role = "header" if rank < n / 2 else "footer"
        elif in_top:
            role = "header"
        elif in_bottom:
            role = "footer"
        else:
            continue
        result.append((index, role))
    return result


def _trim_blank_edges(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start]:
        start += 1
    while end > start and not lines[end - 1]:
        end -= 1
    return lines[start:end]


def strip_running_lines(
    pages: list[tuple[int, list[str]]], config: CleaningConfig
) -> tuple[list[tuple[int, list[str]]], list[RemovedLine]]:
    """`pages` holds (page number, normalized lines) for each PDF text block, in order."""
    current = [(page, list(lines)) for page, lines in pages]
    removed: list[RemovedLine] = []
    window = config.header_footer_window
    max_len = config.header_footer_max_line_length

    while True:
        seen: dict[tuple[Role, str], set[int]] = defaultdict(set)
        for unit, (_, lines) in enumerate(current):
            for index, role in _ranked_roles(lines, window):
                if len(lines[index]) <= max_len:
                    seen[(role, _key(lines[index]))].add(unit)

        threshold = max(
            config.header_footer_min_pages,
            math.ceil(config.header_footer_min_page_ratio * len(current)),
        )
        repeated = {key for key, units in seen.items() if len(units) >= threshold}

        changed = False
        for unit, (page, lines) in enumerate(current):
            ranked = _ranked_roles(lines, window)
            drop: list[tuple[int, Role]] = []

            # Header run: from the top, stop at the first line that does not qualify.
            for index, role in ranked:
                if role != "header" or (role, _key(lines[index])) not in repeated:
                    break
                if len(lines[index]) > max_len:
                    break
                drop.append((index, role))
            # Footer run: from the bottom, same rule.
            for index, role in reversed(ranked):
                if role != "footer" or (role, _key(lines[index])) not in repeated:
                    break
                if len(lines[index]) > max_len:
                    break
                drop.append((index, role))

            if not drop:
                continue
            dropped_indexes = {index for index, _ in drop}
            if not any(line and i not in dropped_indexes for i, line in enumerate(lines)):
                continue  # never leave a page without text
            for index, role in drop:
                removed.append(RemovedLine(page=page, text=lines[index], role=role))
            current[unit] = (
                page,
                _trim_blank_edges(
                    [line for i, line in enumerate(lines) if i not in dropped_indexes]
                ),
            )
            changed = True

        if not changed:
            return current, removed
