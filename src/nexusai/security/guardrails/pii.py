"""PII detection and redaction by pattern (P5-06).

Patterns, not NER: no new dependency, predictable, and testable. Numbers with a check digit
(cards: Luhn; IBAN: mod 97) are confirmed by it, which removes most false positives on ids and
amounts. Findings carry types and positions only; callers log counts, never the values.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum


class PiiType(StrEnum):
    EMAIL = "email"
    CARD = "card_number"
    IBAN = "iban"
    NATIONAL_ID = "national_id"
    PHONE = "phone"


@dataclass(frozen=True)
class PiiFinding:
    type: PiiType
    start: int
    end: int


@dataclass(frozen=True)
class Redaction:
    text: str
    counts: dict[str, int]

    @property
    def changed(self) -> bool:
        return bool(self.counts)


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def luhn_ok(number: str) -> bool:
    digits = [int(d) for d in _digits(number)]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            d = d - 9 if d > 9 else d
        total += d
    return total % 10 == 0


def iban_ok(value: str) -> bool:
    compact = re.sub(r"\s", "", value).upper()
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(numeric) % 97 == 1


# Order is priority: when two findings overlap, the earlier type wins (a card number is not
# also reported as a phone number).
_PATTERNS: list[tuple[PiiType, re.Pattern[str], Callable[[str], bool] | None]] = [
    (PiiType.EMAIL, re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"), None),
    (PiiType.IBAN, re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b"), iban_ok),
    (PiiType.CARD, re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])"), luhn_ok),
    (
        # Egypt (both demo tenants): 14 digits, century 2/3, then YYMMDD. US SSN: 3-2-4.
        PiiType.NATIONAL_ID,
        re.compile(
            r"(?<!\d)[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{7}(?!\d)"
            r"|\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"
        ),
        None,
    ),
    (
        # International (+country) numbers, Egyptian mobiles, and (NNN) NNN-NNNN.
        PiiType.PHONE,
        re.compile(
            r"(?<![\w+])\+\d{1,3}(?:[ .-]?\(?\d+\)?){2,6}(?!\d)"
            r"|(?<!\d)01[0125]\d{8}(?!\d)"
            r"|\(\d{3}\) ?\d{3}-\d{4}\b"
        ),
        lambda v: 8 <= len(_digits(v)) <= 15,
    ),
]


def find_pii(text: str, types: Iterable[PiiType] | None = None) -> list[PiiFinding]:
    wanted = set(types) if types is not None else set(PiiType)
    found: list[PiiFinding] = []
    for pii_type, pattern, check in _PATTERNS:
        if pii_type not in wanted:
            continue
        for match in pattern.finditer(text):
            if check is not None and not check(match.group()):
                continue
            if any(match.start() < f.end and f.start < match.end() for f in found):
                continue
            found.append(PiiFinding(pii_type, match.start(), match.end()))
    return sorted(found, key=lambda f: f.start)


def redact(text: str, types: Iterable[PiiType] | None = None) -> Redaction:
    findings = find_pii(text, types)
    out: list[str] = []
    last = 0
    for f in findings:
        out.append(text[last : f.start])
        out.append(f"[REDACTED:{f.type.value}]")
        last = f.end
    out.append(text[last:])
    return Redaction(text="".join(out), counts=dict(Counter(f.type.value for f in findings)))
