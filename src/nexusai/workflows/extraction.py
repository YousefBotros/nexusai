"""Structured extraction of expense requests and receipts (P6-03).

Three sources: an employee's message (model, JSON mode), a CSV of expenses (no model), and a
PDF receipt (the ingestion parser, then the model). Whatever the source, the result is an
`ExtractionReport`: the fields that could be read, the required fields that are missing, and the
fields the model was unsure of.

The model only proposes values. Each field is validated on its own, so one bad field costs that
field and not the whole request. A category must be one of the organization's policy categories,
and an amount from a message must appear in the message; anything that fails is reported as
missing, never guessed. Whether the request is *allowed* is decided later by the rules engine
(P6-04), never here.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.ingestion.errors import ParseError
from nexusai.ingestion.models import TableBlock, TextBlock
from nexusai.ingestion.registry import parse_document
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt

Source = Literal["text", "csv", "pdf"]
REQUIRED = ("category", "amount", "currency", "expense_date", "description")
DEFAULT_CONFIDENCE_THRESHOLD = 0.7
MAX_MESSAGE_CHARS = 2000
MAX_RECEIPT_CHARS = 8000
MAX_CSV_ROWS = 200
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    merchant: str | None = Field(default=None, max_length=200)
    receipt_date: date | None = None
    total: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


class ExpenseRequest(BaseModel):
    """What the employee is claiming. Every field is optional until the report says otherwise."""

    model_config = ConfigDict(extra="forbid")

    category: str | None = Field(default=None, max_length=100)
    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    expense_date: date | None = None
    quantity: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    receipt: Receipt | None = None


@dataclass(frozen=True)
class ExtractionReport:
    source: Source
    request: ExpenseRequest
    # Required fields with no usable value, in REQUIRED order.
    missing: tuple[str, ...]
    # Fields with a value the model gave less than the threshold confidence in.
    low_confidence: tuple[str, ...]
    confidence: dict[str, float] = field(default_factory=dict)
    # Why a field was dropped, as short codes: {"amount": "not_in_source"}.
    issues: dict[str, str] = field(default_factory=dict)
    # Set when the model or parser failed outright; every field is then missing.
    fallback_reason: str | None = None

    @property
    def complete(self) -> bool:
        return not self.missing


class _Field(BaseModel):
    model_config = ConfigDict(extra="ignore")

    value: Any = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class _Fields(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fields: dict[str, _Field]


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).replace(",", "").strip().lstrip("$£€")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def _normalise(name: str, value: Any, categories: dict[str, str]) -> tuple[Any, str | None]:
    """One field's value after validation, or (None, issue code)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    if name == "category":
        canonical = categories.get(str(value).strip().casefold())
        return (canonical, None) if canonical else (None, "unknown_category")
    if name in {"amount", "quantity", "total"}:
        number = _decimal(value)
        if number is None:
            return None, "not_a_positive_number"
        return number.quantize(Decimal("0.01")), None
    if name in {"expense_date", "receipt_date"}:
        try:
            return date.fromisoformat(str(value).strip()), None
        except ValueError:
            return None, "not_a_date"
    if name == "currency":
        code = str(value).strip().upper()
        return (code, None) if _CURRENCY.match(code) else (None, "not_a_currency_code")
    text = " ".join(str(value).split())
    return (text[:1000], None) if text else (None, None)


def _amount_in_text(amount: Decimal, text: str) -> bool:
    """True if the text states this amount, allowing "180", "180.00" and "1,180.50"."""
    numbers = {_decimal(m) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
    return amount in {n.quantize(Decimal("0.01")) for n in numbers if n is not None}


def _report(
    source: Source,
    values: dict[str, Any],
    confidence: dict[str, float],
    issues: dict[str, str],
    threshold: float,
    *,
    receipt: Receipt | None = None,
    fallback_reason: str | None = None,
) -> ExtractionReport:
    request = ExpenseRequest(**{k: v for k, v in values.items() if v is not None}, receipt=receipt)
    present = request.model_dump()
    return ExtractionReport(
        source=source,
        request=request,
        missing=tuple(name for name in REQUIRED if present.get(name) is None),
        low_confidence=tuple(
            name
            for name, score in confidence.items()
            if present.get(name) is not None and score < threshold
        ),
        confidence=confidence,
        issues=issues,
        fallback_reason=fallback_reason,
    )


class ExpenseExtractor:
    def __init__(
        self,
        llm: LLMClient,
        *,
        categories: list[str],
        expense_prompt: PromptTemplate | None = None,
        receipt_prompt: PromptTemplate | None = None,
        threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        timeout_s: float = 15.0,
    ) -> None:
        self._llm = llm
        self._categories = {c.casefold(): c for c in categories}
        self._category_list = list(categories)
        self._expense_prompt = expense_prompt or load_prompt("expense_extract", "v1")
        self._receipt_prompt = receipt_prompt or load_prompt("receipt_extract", "v1")
        self._threshold = threshold
        self._timeout = timeout_s

    # -- model calls -----------------------------------------------------------------------

    def _ask(self, prompt: PromptTemplate, **values: str) -> dict[str, _Field]:
        response = self._llm.complete(
            system=prompt.system,
            user=prompt.render_user(**values),
            json_mode=True,
            timeout_s=self._timeout,
        )
        return _Fields.model_validate(json.loads(response.text)).fields

    def _read(
        self, raw: dict[str, _Field], names: tuple[str, ...]
    ) -> tuple[dict[str, Any], dict[str, float], dict[str, str]]:
        values: dict[str, Any] = {}
        confidence: dict[str, float] = {}
        issues: dict[str, str] = {}
        for name in names:
            item = raw.get(name)
            if item is None:
                continue
            value, issue = _normalise(name, item.value, self._categories)
            if issue:
                issues[name] = issue
            if value is not None:
                values[name] = value
                confidence[name] = item.confidence
        return values, confidence, issues

    # -- sources ---------------------------------------------------------------------------

    def from_text(self, message: str, *, today: date) -> ExtractionReport:
        text = message[:MAX_MESSAGE_CHARS]
        names = ("category", "amount", "currency", "expense_date", "quantity", "description")
        try:
            raw = self._ask(
                self._expense_prompt,
                today=today.isoformat(),
                categories=json.dumps(self._category_list),
                message=text,
            )
        except (LLMError, ValueError, ValidationError) as exc:
            return _report("text", {}, {}, {}, self._threshold, fallback_reason=type(exc).__name__)
        values, confidence, issues = self._read(raw, names)
        # A model can invent a plausible amount; the employee must have written it.
        if "amount" in values and not _amount_in_text(values["amount"], text):
            del values["amount"], confidence["amount"]
            issues["amount"] = "not_in_source"
        return _report("text", values, confidence, issues, self._threshold)

    def receipt_from_pdf(self, filename: str, content: bytes) -> ExtractionReport:
        """Read a PDF receipt; the request is pre-filled with its total, date and currency."""
        try:
            text = receipt_text(filename, content)
        except ParseError as exc:
            return _report("pdf", {}, {}, {}, self._threshold, fallback_reason=type(exc).__name__)
        return self.receipt_from_text(text)

    def receipt_from_text(self, text: str) -> ExtractionReport:
        """Receipt facts from text already parsed out of the file (see `receipt_text`)."""
        text = text[:MAX_RECEIPT_CHARS]
        if not text.strip():
            return _report("pdf", {}, {}, {}, self._threshold, fallback_reason="empty_receipt")
        try:
            raw = self._ask(self._receipt_prompt, receipt=text)
        except (LLMError, ValueError, ValidationError) as exc:
            return _report("pdf", {}, {}, {}, self._threshold, fallback_reason=type(exc).__name__)
        found, confidence, issues = self._read(
            raw, ("merchant", "receipt_date", "total", "currency")
        )
        if "total" in found and not _amount_in_text(found["total"], text):
            del found["total"], confidence["total"]
            issues["total"] = "not_in_source"
        receipt = Receipt(**found)
        values = {
            "amount": receipt.total,
            "currency": receipt.currency,
            "expense_date": receipt.receipt_date,
        }
        mapped = {"amount": "total", "currency": "currency", "expense_date": "receipt_date"}
        request_confidence = {k: confidence[v] for k, v in mapped.items() if v in confidence}
        return _report("pdf", values, request_confidence, issues, self._threshold, receipt=receipt)


_CSV_COLUMNS = {
    "category": "category",
    "amount": "amount",
    "currency": "currency",
    "date": "expense_date",
    "expense_date": "expense_date",
    "quantity": "quantity",
    "description": "description",
}


def requests_from_csv(
    content: bytes, *, categories: list[str], max_rows: int = MAX_CSV_ROWS
) -> list[ExtractionReport]:
    """One report per data row. No model: a CSV is already structured, so values are exact
    (confidence 1.0) or reported as issues. Unknown columns are ignored."""
    lookup = {c.casefold(): c for c in categories}
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    header = {
        column: _CSV_COLUMNS[column.strip().casefold()]
        for column in reader.fieldnames or []
        if column and column.strip().casefold() in _CSV_COLUMNS
    }
    reports: list[ExtractionReport] = []
    for row in reader:
        if len(reports) >= max_rows:
            break
        values: dict[str, Any] = {}
        issues: dict[str, str] = {}
        for column, name in header.items():
            value, issue = _normalise(name, row.get(column), lookup)
            if issue:
                issues[name] = issue
            if value is not None:
                values[name] = value
        confidence = dict.fromkeys(values, 1.0)
        reports.append(_report("csv", values, confidence, issues, DEFAULT_CONFIDENCE_THRESHOLD))
    return reports


def receipt_text(filename: str, content: bytes) -> str:
    """The text of a receipt file, by the ingestion parsers (no model). Raises ParseError."""
    parsed = parse_document(filename, content)
    return _plain_text(parsed.blocks)[:MAX_RECEIPT_CHARS]


def _plain_text(blocks: tuple[TextBlock | TableBlock, ...]) -> str:
    lines: list[str] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            lines.append(block.text)
        else:
            lines.extend(" | ".join(cell or "" for cell in row) for row in block.rows)
    return "\n".join(lines)
