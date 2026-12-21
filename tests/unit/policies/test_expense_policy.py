from pathlib import Path

import docx
import pytest

from nexusai.policies.expense import load_expense_policy

REPO_ROOT = Path(__file__).resolve().parents[3]


def _limits_table(path: Path) -> list[tuple[str, str, str]]:
    """The policy's "Category | Limit | Notes" table, without its header row."""
    for table in docx.Document(str(path)).tables:
        rows = [tuple(cell.text.strip() for cell in row.cells) for row in table.rows]
        if rows and rows[0] == ("Category", "Limit", "Notes"):
            return [(r[0], r[1], r[2]) for r in rows[1:]]
    raise AssertionError(f"no limits table in {path.name}")


@pytest.mark.parametrize("org_slug", ["acmebank", "telcoco"])
def test_the_checked_in_limits_match_the_source_policy_table(org_slug: str) -> None:
    policy = load_expense_policy(org_slug)
    assert policy is not None

    expected = _limits_table(REPO_ROOT / policy.source_path)

    assert [(c.category, c.rendered_limit(), c.notes) for c in policy.categories] == expected


def _paragraphs(path: Path) -> str:
    return "\n".join(p.text for p in docx.Document(str(path)).paragraphs)


@pytest.mark.parametrize("org_slug", ["acmebank", "telcoco"])
def test_every_rule_value_is_quoted_from_the_source_policy(org_slug: str) -> None:
    policy = load_expense_policy(org_slug)
    assert policy is not None
    text = _paragraphs(REPO_ROOT / policy.source_path)
    rules = policy.rules

    assert rules.receipt_required_over.source in text
    assert f"over ${rules.receipt_required_over.amount}" in rules.receipt_required_over.source
    assert rules.submission_window.source in text
    assert f"within {rules.submission_window.days} days" in rules.submission_window.source
    assert rules.approval_tiers.source in text
    for tier in rules.approval_tiers.tiers:
        if tier.up_to is not None:
            assert f"${tier.up_to:,}" in rules.approval_tiers.source
    if rules.per_diem is not None:
        assert rules.per_diem.source in text
        assert f"${rules.per_diem.amount}" in rules.per_diem.source
    notes = {c.category: c.notes for c in policy.categories}
    for category in rules.receipt_exempt_categories:
        assert "no receipt" in notes[category].lower()


def test_an_organization_without_a_policy_file_gets_none() -> None:
    assert load_expense_policy("noorg") is None


@pytest.mark.parametrize("slug", ["../acmebank", "acme/bank", "", "acmebank.json"])
def test_a_slug_that_is_not_a_plain_name_never_reaches_the_filesystem(slug: str) -> None:
    assert load_expense_policy(slug) is None
