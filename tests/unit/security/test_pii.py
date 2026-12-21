"""P5-06: PII patterns find what they should and leave amounts, dates and ids alone."""

import pytest

from nexusai.security.guardrails.pii import PiiType, find_pii, iban_ok, luhn_ok, redact


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("mail me at a.b+hr@acme-bank.com.eg please", PiiType.EMAIL),
        ("card 4111 1111 1111 1111", PiiType.CARD),
        ("card 5500-0000-0000-0004", PiiType.CARD),
        ("IBAN EG380019000500000000263180002", PiiType.IBAN),
        ("IBAN GB82 WEST 1234 5698 7654 32", PiiType.IBAN),
        ("national id 29001011234567", PiiType.NATIONAL_ID),
        ("ssn 123-45-6789", PiiType.NATIONAL_ID),
        ("call +20 100 123 4567", PiiType.PHONE),
        ("mobile 01012345678", PiiType.PHONE),
        ("office (212) 555-0199", PiiType.PHONE),
    ],
)
def test_each_type_is_found(text: str, kind: PiiType) -> None:
    assert [f.type for f in find_pii(text)] == [kind]


@pytest.mark.parametrize(
    "text",
    [
        "The hotel limit is 5000 EGP per night.",
        "Invoice INV-2026-0047 for 123443.19 USD, PO-46557.",
        "Submitted on 2026-08-30, due 2026-09-29.",
        "card 4111 1111 1111 1112",  # fails Luhn
        "IBAN EG380019000500000000263180003",  # fails mod 97
        "ssn 000-12-3456",  # never issued
        "cost centre CC-4400, employee E-10293",
    ],
)
def test_amounts_dates_ids_and_bad_check_digits_are_not_pii(text: str) -> None:
    assert find_pii(text) == []


def test_redaction_replaces_values_with_their_type_and_counts_them() -> None:
    out = redact("a@b.co and c@d.co, card 4111111111111111")

    assert out.text == "[REDACTED:email] and [REDACTED:email], card [REDACTED:card_number]"
    assert out.counts == {"email": 2, "card_number": 1}


def test_redaction_can_be_limited_to_some_types() -> None:
    out = redact("hr@acme.com, card 4111111111111111", [PiiType.CARD])

    assert out.text == "hr@acme.com, card [REDACTED:card_number]"


def test_a_card_number_is_not_also_reported_as_a_phone_number() -> None:
    assert [f.type for f in find_pii("+4111111111111111")] == [PiiType.CARD]


def test_check_digit_helpers() -> None:
    assert luhn_ok("4111111111111111") and not luhn_ok("4111111111111112")
    assert iban_ok("GB82WEST12345698765432") and not iban_ok("GB82WEST12345698765433")
