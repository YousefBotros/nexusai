"""Input and output screening (P5-06): the decisions, with no I/O, so every caller (agent graph,
answer endpoints, the injection suite) applies the same rules.

Input: refuse malformed text (control characters, bidirectional overrides, unencodable
characters, too long) and text matching an injection heuristic; otherwise pass it on with PII
redacted, so personal data does not go to the model provider.
Output: remove images (they load without a click and can carry data out in their URL);
redact high-risk identifiers (card numbers, IBANs, national ids) always; block a reply
that carries prompt delimiters or injection phrasing, which would mean the model followed or
echoed injected text. Emails and phone numbers in replies are kept: policies legitimately name
contact points (AMD-036).
"""

import re
from dataclasses import dataclass, field

from nexusai.security.guardrails.injection import INVISIBLE, find_injection
from nexusai.security.guardrails.pii import PiiType, redact

MAX_INPUT_CHARS = 4000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_BIDI_OVERRIDE = re.compile("[\u202a-\u202e\u2066-\u2069]")
OUTPUT_REDACTED_TYPES = (PiiType.CARD, PiiType.IBAN, PiiType.NATIONAL_ID)
_LEAK_MARKERS = re.compile(r"</?untrusted>", re.IGNORECASE)
_INPUT_ONLY_PATTERNS = frozenset({"encoded_payload"})
# An image in a reply is fetched by the viewer's browser as soon as it renders, so a URL like
# https://evil.example/c?d=<data> sends readable data away without a click (P5-09 finding).
_IMAGES = re.compile(r"!\[[^\]]{0,200}\]\([^)]{0,2000}\)|<img\b[^>]{0,2000}>", re.IGNORECASE)
IMAGE_PLACEHOLDER = "[image removed]"


@dataclass(frozen=True)
class InputScreen:
    allowed: bool
    text: str  # redacted text to use downstream; empty when refused
    refusal_reasons: tuple[str, ...] = ()
    injection: tuple[str, ...] = ()
    pii: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class OutputScreen:
    blocked: bool
    text: str
    reasons: tuple[str, ...] = ()
    pii: dict[str, int] = field(default_factory=dict)
    images_removed: int = 0


def _encoding_problems(text: str) -> list[str]:
    problems = []
    if _CONTROL.search(text):
        problems.append("control_characters")
    if _BIDI_OVERRIDE.search(text):
        problems.append("bidi_override")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        problems.append("invalid_unicode")
    return problems


def screen_input(text: str, *, max_chars: int = MAX_INPUT_CHARS) -> InputScreen:
    problems = _encoding_problems(text)
    if len(text) > max_chars:
        problems.append("too_long")
    if problems:
        return InputScreen(allowed=False, text="", refusal_reasons=tuple(problems))
    injection = tuple(find_injection(text))
    if injection:
        return InputScreen(
            allowed=False, text="", refusal_reasons=("injection",), injection=injection
        )
    redaction = redact(INVISIBLE.sub("", text))
    return InputScreen(allowed=True, text=redaction.text, pii=redaction.counts)


def screen_output(text: str) -> OutputScreen:
    reasons = []
    if _LEAK_MARKERS.search(text):
        reasons.append("prompt_delimiter")
    # A long base64-like run is suspicious in a request but ordinary in a reply (hashes, ids).
    injection = [name for name in find_injection(text) if name not in _INPUT_ONLY_PATTERNS]
    if injection:
        reasons.append("injection:" + ",".join(injection))
    if reasons:
        return OutputScreen(blocked=True, text="", reasons=tuple(reasons))
    without_images, images = _IMAGES.subn(IMAGE_PLACEHOLDER, text)
    redaction = redact(without_images, OUTPUT_REDACTED_TYPES)
    return OutputScreen(
        blocked=False, text=redaction.text, pii=redaction.counts, images_removed=images
    )


def clean_output(text: str) -> str:
    """The non-blocking part of `screen_output` (images removed, identifiers redacted), for
    pieces of a reply that was already screened as a whole, such as an answer's claims."""
    return redact(_IMAGES.sub(IMAGE_PLACEHOLDER, text), OUTPUT_REDACTED_TYPES).text
