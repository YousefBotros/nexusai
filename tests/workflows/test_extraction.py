"""P6-03: structured extraction from text, CSV and PDF receipts."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from nexusai.llm.base import LLMTimeout
from nexusai.llm.fake import FakeLLM
from nexusai.workflows.extraction import ExpenseExtractor, requests_from_csv
from tests.unit.ingestion.builders import make_pdf

CATEGORIES = ["Hotel (domestic)", "Meals while travelling", "Mileage"]
TODAY = date(2026, 12, 21)
MESSAGE = "I stayed 2 nights at the Hilton on 3 Nov for a client visit, 180 USD in total."


def fields(**values: Any) -> str:
    """A model reply; a bare value gets confidence 0.95, a tuple is (value, confidence)."""
    out = {
        name: {"value": v[0], "confidence": v[1]}
        if isinstance(v, tuple)
        else {"value": v, "confidence": 0.95}
        for name, v in values.items()
    }
    return json.dumps({"fields": out})


GOOD = fields(
    category="Hotel (domestic)",
    amount="180.00",
    currency="USD",
    expense_date="2026-11-03",
    quantity="2",
    description="Hotel, client visit",
)


def extractor(*replies: str | BaseException) -> tuple[ExpenseExtractor, FakeLLM]:
    llm = FakeLLM(list(replies))
    return ExpenseExtractor(llm, categories=CATEGORIES), llm


# --- text ---------------------------------------------------------------------------------


def test_a_complete_message_yields_a_complete_request() -> None:
    ex, _ = extractor(GOOD)

    report = ex.from_text(MESSAGE, today=TODAY)

    assert report.complete
    assert report.request.amount == Decimal("180.00")
    assert report.request.expense_date == date(2026, 11, 3)
    assert report.request.quantity == Decimal("2.00")
    assert report.low_confidence == ()


def test_the_model_is_called_in_json_mode_with_the_message_delimited() -> None:
    ex, llm = extractor(GOOD)

    ex.from_text(MESSAGE, today=TODAY)

    _, user, json_mode = llm.calls[0]
    assert json_mode
    assert f"<untrusted>\n{MESSAGE}\n</untrusted>" in user
    assert "2026-12-21" in user and "Hotel (domestic)" in user


def test_fields_the_message_does_not_state_are_reported_missing() -> None:
    ex, _ = extractor(fields(category="Hotel (domestic)", amount="180", currency=None))

    report = ex.from_text("Hotel, 180 for last week", today=TODAY)

    assert report.missing == ("currency", "expense_date", "description")
    assert not report.complete


def test_an_amount_the_employee_never_wrote_is_dropped() -> None:
    ex, _ = extractor(fields(amount="250.00", currency="USD"))

    report = ex.from_text("Please file my hotel bill from 3 Nov", today=TODAY)

    assert report.request.amount is None
    assert report.issues["amount"] == "not_in_source"
    assert "amount" in report.missing


def test_amounts_written_with_separators_still_match() -> None:
    ex, _ = extractor(fields(amount="1180.5"))

    report = ex.from_text("Conference hotel came to $1,180.50", today=TODAY)

    assert report.request.amount == Decimal("1180.50")


def test_a_category_outside_the_policy_is_not_accepted() -> None:
    ex, _ = extractor(fields(category="Spa treatment"))

    report = ex.from_text("Spa, 90 USD", today=TODAY)

    assert report.request.category is None
    assert report.issues["category"] == "unknown_category"


def test_a_category_is_matched_regardless_of_case() -> None:
    ex, _ = extractor(fields(category="hotel (DOMESTIC)"))

    assert ex.from_text("hotel", today=TODAY).request.category == "Hotel (domestic)"


@pytest.mark.parametrize(
    ("name", "value", "issue"),
    [
        ("amount", "-5", "not_a_positive_number"),
        ("amount", "lots", "not_a_positive_number"),
        ("expense_date", "3rd of Nov", "not_a_date"),
        ("currency", "dollars", "not_a_currency_code"),
    ],
)
def test_one_invalid_field_costs_only_that_field(name: str, value: str, issue: str) -> None:
    ex, _ = extractor(fields(**{name: value}, description="Taxi to the airport"))

    report = ex.from_text("Taxi to the airport, lots", today=TODAY)

    assert report.issues[name] == issue
    assert report.request.description == "Taxi to the airport"


def test_unsure_fields_are_reported_as_low_confidence() -> None:
    ex, _ = extractor(
        fields(category=("Hotel (domestic)", 0.4), amount="180", expense_date=("2026-11-03", 0.5))
    )

    report = ex.from_text(MESSAGE, today=TODAY)

    assert report.low_confidence == ("category", "expense_date")


@pytest.mark.parametrize(
    "reply",
    ["not json", json.dumps({"no_fields": True}), LLMTimeout("slow")],
    ids=["not-json", "wrong-shape", "timeout"],
)
def test_a_failed_model_call_means_everything_is_missing_not_a_crash(
    reply: str | BaseException,
) -> None:
    ex, _ = extractor(reply)

    report = ex.from_text(MESSAGE, today=TODAY)

    assert report.missing == ("category", "amount", "currency", "expense_date", "description")
    assert report.fallback_reason is not None


def test_extra_keys_from_the_model_are_ignored() -> None:
    reply = json.loads(GOOD)
    reply["fields"]["user_id"] = {"value": "someone-else", "confidence": 1.0}
    reply["approved"] = True
    ex, _ = extractor(json.dumps(reply))

    report = ex.from_text(MESSAGE, today=TODAY)

    assert report.complete
    assert "user_id" not in report.request.model_dump()


# --- PDF receipts -------------------------------------------------------------------------

RECEIPT = ["Hilton Cairo\nDate: 2026-11-03\nRoom 2 nights\nTotal: 180.00 USD"]


def test_a_pdf_receipt_prefills_amount_date_and_currency() -> None:
    ex, llm = extractor(
        fields(merchant="Hilton Cairo", receipt_date="2026-11-03", total="180.00", currency="USD")
    )

    report = ex.receipt_from_pdf("receipt.pdf", make_pdf(RECEIPT))

    assert report.source == "pdf"
    assert report.request.receipt is not None
    assert report.request.receipt.merchant == "Hilton Cairo"
    assert (report.request.amount, report.request.currency) == (Decimal("180.00"), "USD")
    assert report.missing == ("category", "description")
    assert "Total: 180.00 USD" in llm.calls[0][1]


def test_a_receipt_total_that_is_not_on_the_receipt_is_dropped() -> None:
    ex, _ = extractor(fields(total="999.00"))

    report = ex.receipt_from_pdf("receipt.pdf", make_pdf(RECEIPT))

    assert report.request.amount is None
    assert report.issues["total"] == "not_in_source"


def test_an_unreadable_pdf_is_reported_without_calling_the_model() -> None:
    ex, llm = extractor()

    report = ex.receipt_from_pdf("receipt.pdf", b"%PDF-1.4 broken")

    assert report.fallback_reason is not None
    assert llm.calls == []


# --- CSV ----------------------------------------------------------------------------------


def test_each_csv_row_becomes_a_report_without_a_model() -> None:
    content = (
        b"Date,Category,Amount,Currency,Description,Quantity,Notes\n"
        b"2026-11-03,Hotel (domestic),180.00,USD,Client visit,2,ignored\n"
        b"2026-11-04,Spa,abc,usd,,,\n"
    )

    first, second = requests_from_csv(content, categories=CATEGORIES)

    assert first.complete and first.request.quantity == Decimal("2.00")
    assert first.confidence["amount"] == 1.0
    assert second.issues == {"category": "unknown_category", "amount": "not_a_positive_number"}
    assert second.request.currency == "USD"
    assert second.missing == ("category", "amount", "description")


def test_a_csv_is_cut_at_the_row_limit() -> None:
    rows = b"".join(b"2026-11-03,Mileage,10,USD,Trip\n" for _ in range(5))

    reports = requests_from_csv(
        b"date,category,amount,currency,description\n" + rows, categories=CATEGORIES, max_rows=3
    )

    assert len(reports) == 3
