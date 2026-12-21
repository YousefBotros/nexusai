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


def test_an_organization_without_a_policy_file_gets_none() -> None:
    assert load_expense_policy("noorg") is None


@pytest.mark.parametrize("slug", ["../acmebank", "acme/bank", "", "acmebank.json"])
def test_a_slug_that_is_not_a_plain_name_never_reaches_the_filesystem(slug: str) -> None:
    assert load_expense_policy(slug) is None
