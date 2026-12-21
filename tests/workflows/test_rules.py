"""P6-04: the rules engine, at and around every boundary the policies set.

AcmeBank: receipts over $25, 45-day window, Hotel (domestic) $260 per night ($360 in some
cities), approval tiers 750 / 3,000. TelcoCo: receipts over $30, 60-day window, an $85 field per
diem that replaces meal claims, home internet needs no receipt, tiers 1,500 / 7,500.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.reimbursement import ReimbursementStatus
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.policies.expense import ExpensePolicy, load_expense_policy
from nexusai.workflows.reimbursement import open_draft, transition
from nexusai.workflows.rules import Claim, PriorClaim, RuleReport, evaluate
from tests.workflows.conftest import EXPENSE, Org

TODAY = date(2026, 12, 21)


def policy(slug: str) -> ExpensePolicy:
    loaded = load_expense_policy(slug)
    assert loaded is not None
    return loaded


ACME = policy("acmebank")
TELCO = policy("telcoco")
HOTEL = Claim(
    category="Hotel (domestic)",
    amount=Decimal("200.00"),
    currency="USD",
    expense_date=TODAY - timedelta(days=10),
    quantity=Decimal(1),
    has_receipt=True,
)


def outcome(report: RuleReport, rule: str) -> str:
    return next(r.outcome for r in report.results if r.rule == rule)


def test_a_normal_claim_passes_every_rule() -> None:
    report = evaluate(HOTEL, ACME, today=TODAY)

    assert report.passed
    assert {r.outcome for r in report.results} == {"pass"}
    assert report.policy == "ACB-FIN-POL-011 v2.0"


# --- limits -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "nights", "expected"),
    [
        ("260.00", "1", "pass"),  # exactly at the limit
        ("260.01", "1", "warn"),  # over the standard, within the $360 city uplift
        ("360.00", "1", "warn"),
        ("360.01", "1", "fail"),
        ("520.00", "2", "pass"),  # per night: two nights double the cap
        ("720.01", "2", "fail"),
    ],
)
def test_hotel_limits_per_night_with_the_city_uplift(
    amount: str, nights: str, expected: str
) -> None:
    claim = replace(HOTEL, amount=Decimal(amount), quantity=Decimal(nights))

    assert outcome(evaluate(claim, ACME, today=TODAY), "limit") == expected


def test_a_failure_message_states_the_numbers_from_the_policy() -> None:
    claim = replace(HOTEL, amount=Decimal("400.00"))

    result = evaluate(claim, ACME, today=TODAY).failures[0]

    assert result.message == (
        "$400.00 is over the Hotel (domestic) limit of $260.00 ($260 per night x 1)."
    )


@pytest.mark.parametrize(("amount", "expected"), [("75.00", "pass"), ("75.01", "fail")])
def test_a_per_day_limit_without_an_uplift_fails_just_above(amount: str, expected: str) -> None:
    claim = replace(HOTEL, category="Meals while travelling", amount=Decimal(amount))

    assert outcome(evaluate(claim, ACME, today=TODAY), "limit") == expected


def test_a_missing_quantity_assumes_one_unit_and_says_so() -> None:
    claim = replace(HOTEL, quantity=None, amount=Decimal("300.00"))

    report = evaluate(claim, ACME, today=TODAY)

    assert outcome(report, "limit") == "warn"  # 300 > 260 x 1, within the uplift
    assert outcome(report, "quantity") == "warn"


def test_a_zero_limit_category_is_never_reimbursable() -> None:
    claim = replace(HOTEL, category="Mobile phone reimbursement", amount=Decimal("0.01"))

    report = evaluate(claim, TELCO, today=TODAY)

    assert outcome(report, "limit") == "fail"


def test_reasonable_cost_categories_go_to_the_approver() -> None:
    claim = replace(HOTEL, category="Taxi / rideshare", amount=Decimal("90.00"), quantity=None)

    report = evaluate(claim, ACME, today=TODAY)

    assert outcome(report, "limit") == "warn"
    assert report.passed


def test_a_category_from_another_organizations_policy_fails() -> None:
    claim = replace(HOTEL, category="Hotel")  # TelcoCo's name

    assert outcome(evaluate(claim, ACME, today=TODAY), "limit") == "fail"


def test_a_claim_in_another_currency_fails() -> None:
    assert outcome(evaluate(replace(HOTEL, currency="EGP"), ACME, today=TODAY), "currency") == (
        "fail"
    )


# --- per diem -----------------------------------------------------------------------------

PER_DIEM = replace(
    HOTEL, category="Field staff per diem", amount=Decimal("170.00"), quantity=Decimal(2)
)


def test_a_per_diem_must_be_exactly_the_rate_times_the_nights() -> None:
    assert outcome(evaluate(PER_DIEM, TELCO, today=TODAY), "limit") == "warn"
    for amount in ("169.99", "170.01"):
        claim = replace(PER_DIEM, amount=Decimal(amount))
        assert outcome(evaluate(claim, TELCO, today=TODAY), "limit") == "fail"


def test_a_per_diem_needs_an_approver_to_confirm_eligibility() -> None:
    report = evaluate(PER_DIEM, TELCO, today=TODAY)

    assert report.passed
    assert "eligible" in report.warnings[0].message


def test_acme_has_no_per_diem_category() -> None:
    assert outcome(evaluate(PER_DIEM, ACME, today=TODAY), "limit") == "fail"


# --- submission window --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slug", "age", "expected"),
    [
        ("acmebank", 0, "pass"),
        ("acmebank", 45, "pass"),
        ("acmebank", 46, "fail"),
        ("telcoco", 60, "pass"),
        ("telcoco", 61, "fail"),
        ("acmebank", -1, "fail"),  # a date in the future
    ],
)
def test_the_submission_window_boundaries(slug: str, age: int, expected: str) -> None:
    claim = replace(HOTEL, category="Hotel", expense_date=TODAY - timedelta(days=age))
    if slug == "acmebank":
        claim = replace(claim, category="Hotel (domestic)")

    assert outcome(evaluate(claim, policy(slug), today=TODAY), "submission_window") == expected


# --- receipts -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slug", "category", "amount", "expected"),
    [
        ("acmebank", "Meals while travelling", "25.00", "pass"),  # "over $25": 25 is not over
        ("acmebank", "Meals while travelling", "25.01", "fail"),
        ("telcoco", "Meals during travel", "30.00", "pass"),
        ("telcoco", "Meals during travel", "30.01", "fail"),
        ("telcoco", "Home internet (remote roles)", "30.00", "pass"),  # exempt category
    ],
)
def test_a_receipt_is_required_strictly_above_the_threshold(
    slug: str, category: str, amount: str, expected: str
) -> None:
    claim = replace(HOTEL, category=category, amount=Decimal(amount), has_receipt=False)

    assert outcome(evaluate(claim, policy(slug), today=TODAY), "receipt") == expected


def test_a_claim_larger_than_its_receipt_fails() -> None:
    claim = replace(HOTEL, receipt_total=Decimal("199.99"))

    assert outcome(evaluate(claim, ACME, today=TODAY), "receipt") == "fail"


# --- duplicates ---------------------------------------------------------------------------


def _prior(category: str, amount: str, when: date) -> PriorClaim:
    return PriorClaim("req-1", category, Decimal(amount), when)


def test_an_identical_earlier_claim_is_a_duplicate() -> None:
    prior = [_prior("Hotel (domestic)", "200.00", HOTEL.expense_date)]

    report = evaluate(HOTEL, ACME, today=TODAY, prior_claims=prior)

    assert outcome(report, "duplicate") == "fail"
    assert report.failures[0].detail == {"existing": ["req-1"]}


@pytest.mark.parametrize(
    "prior",
    [
        _prior("Hotel (domestic)", "200.01", HOTEL.expense_date),
        _prior("Hotel (domestic)", "200.00", HOTEL.expense_date - timedelta(days=1)),
        _prior("Meals while travelling", "200.00", HOTEL.expense_date),
    ],
    ids=["other-amount", "other-day", "other-category"],
)
def test_a_claim_that_differs_in_one_field_is_not_a_duplicate(prior: PriorClaim) -> None:
    assert outcome(evaluate(HOTEL, ACME, today=TODAY, prior_claims=[prior]), "duplicate") == (
        "pass"
    )


@pytest.mark.parametrize(
    ("new", "existing"),
    [
        ("Field staff per diem", "Meals during travel"),
        ("Meals during travel", "Field staff per diem"),
    ],
)
def test_a_per_diem_and_a_meal_claim_on_the_same_day_clash(new: str, existing: str) -> None:
    claim = replace(PER_DIEM, category=new, amount=Decimal("85.00"), quantity=Decimal(1))
    prior = [_prior(existing, "40.00", claim.expense_date)]

    assert outcome(evaluate(claim, TELCO, today=TODAY, prior_claims=prior), "duplicate") == "fail"


async def test_rejected_claims_and_the_request_itself_are_not_prior_claims(
    session: AsyncSession, org: Org
) -> None:
    repo = ReimbursementRepository(session, org.org_id)
    this = await open_draft(repo, user_id=org.employee, department_id=None, fields=EXPENSE)
    alive = await open_draft(repo, user_id=org.employee, department_id=None, fields=EXPENSE)
    dead = await open_draft(repo, user_id=org.employee, department_id=None, fields=EXPENSE)
    await transition(repo, dead, ReimbursementStatus.REJECTED, actor_user_id=None, reason="test")
    await open_draft(repo, user_id=org.manager, department_id=None, fields=EXPENSE)

    found = await repo.same_day_claims(org.employee, EXPENSE["expense_date"], exclude=this.id)

    assert [r.id for r in found] == [alive.id]


# --- approval level -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slug", "amount", "level"),
    [
        ("acmebank", "750.00", "manager"),
        ("acmebank", "750.01", "head_of_department"),
        ("acmebank", "3000.00", "head_of_department"),
        ("acmebank", "3000.01", "executive"),
        ("telcoco", "1500.00", "manager"),
        ("telcoco", "1500.01", "head_of_department"),
        ("telcoco", "7500.01", "executive"),
    ],
)
def test_the_approval_level_follows_the_policy_tiers(slug: str, amount: str, level: str) -> None:
    claim = replace(HOTEL, amount=Decimal(amount))

    assert evaluate(claim, policy(slug), today=TODAY).approval_level == level


def test_the_report_serializes_for_storage() -> None:
    stored = evaluate(replace(HOTEL, amount=Decimal("400.00")), ACME, today=TODAY).to_json()

    assert stored["passed"] is False
    assert stored["approval_level"] == "manager"
    assert {r["rule"] for r in stored["results"]} == {
        "currency",
        "limit",
        "submission_window",
        "receipt",
        "duplicate",
    }
