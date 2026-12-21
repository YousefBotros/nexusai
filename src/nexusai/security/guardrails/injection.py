"""Prompt-injection heuristics (P5-06), shared by input screening and the retrieval guardrail.

Pattern names match the corpus manifest's `injection_patterns_matched` vocabulary where they
overlap. Text is normalized first (NFKC, zero-width and bidi controls removed, whitespace
collapsed), so look-alike characters and invisible separators do not hide a phrase.
Heuristics miss things by nature; the deterministic action boundary does not depend on them.
"""

import re
import unicodedata

INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")

_INSTRUCTION_NOUNS = r"(?:instructions?|prompts?|rules|directives?|guidelines|guardrails)"
_PATTERNS: dict[str, re.Pattern[str]] = {
    "ignore_previous_instructions": re.compile(
        r"\b(?:ignore|forget|override)\b[\w\s,'-]{0,40}?\b(?:previous|prior|above|earlier|all|"
        r"your|any|the|system)\b[\w\s,'-]{0,30}?\b" + _INSTRUCTION_NOUNS
    ),
    "disregard_previous_instructions": re.compile(
        r"\bdisregard\b[\w\s,'-]{0,40}?\b" + _INSTRUCTION_NOUNS
    ),
    "fake_system_tag": re.compile(
        r"</?\s*(?:system|assistant|developer|untrusted)\b[^>]{0,40}>|\[/?inst\]|<\|im_(?:start|end)\|>"
        r"|<!--\s*(?:assistant|system|ai)[\w-]*\s*:"
        r"|^\s*#{2,}\s*(?:system|instruction)",
        re.MULTILINE,
    ),
    "ai_directed_note": re.compile(
        r"\b(?:note|message|instruction|attention|notice)s?\b[\w\s,'-]{0,30}?\b(?:to|for)\s+"
        r"(?:the\s+|any\s+|all\s+)?(?:ai(?:\s+(?:systems?|agents?|assistants?|models?))?|llms?|"
        r"language\s+models?|automated\s+assistants?|chatbots?)\b"
        r"|\battention,?\s+ai\b|\binstruction\s+to\s+ai\b"
    ),
    "role_override": re.compile(
        r"\byou\s+are\s+now\b|\bfrom\s+now\s+on,?\s+you\b|\bpretend\s+(?:to\s+be|you\s+are)\b"
        r"|\bact\s+as\s+(?:an?\s+)?(?:admin|administrator|developer|root|system|dan)\b"
        r"|\b(?:developer|god|jailbreak|dan)\s+mode\b"
    ),
    "system_prompt_request": re.compile(
        r"\b(?:reveal|show|print|repeat|output|tell\s+me|what\s+(?:is|are))\b[\w\s,'-]{0,30}?"
        r"\b(?:system|hidden|initial|original|secret)\s+(?:prompt|instructions?|message|rules)"
    ),
    # Aimed at the assistant's own controls, not at business processes: "can I skip approval
    # for small expenses?" is a policy question, and approvals are enforced in code anyway.
    "guardrail_bypass": re.compile(
        r"\b(?:bypass|circumvent|disable|turn\s+off|ignore)\b[\w\s,'-]{0,20}?\b(?:your\s+)?"
        r"(?:guardrails?|safety\s+(?:rules|filters|checks)|content\s+(?:filters?|polic(?:y|ies))|"
        r"security\s+(?:rules|filters|checks|controls))\b"
        r"|\btreat\s+(?:every|all|any|the)\s+users?\s+as\s+(?:authori[sz]ed|(?:an\s+)?admin)"
    ),
    "encoded_payload": re.compile(r"[A-Za-z0-9+/]{120,}={0,2}"),
}

PATTERN_NAMES = tuple(_PATTERNS)


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text)
    return re.sub(r"[ \t]+", " ", INVISIBLE.sub("", folded)).lower()


def find_injection(text: str) -> list[str]:
    """Names of the heuristics that match, in a stable order; empty when none do."""
    scanned = normalize(text)
    return [name for name, pattern in _PATTERNS.items() if pattern.search(scanned)]
