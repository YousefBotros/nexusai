"""Metadata filters only narrow a scope. They never widen it or remove organization conditions."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from qdrant_client import models

from nexusai.rag.scope import RetrievalFilters, RetrievalScope, RetrievalScopeError

ORG = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
DOC = uuid.UUID("00000000-0000-0000-0000-000000000001")


def scope() -> RetrievalScope:
    return RetrievalScope(org_id=ORG, user_id=uuid.uuid4(), document_ids=frozenset({DOC}))


def keys(flt: models.Filter) -> list[str]:
    return [c.key for c in flt.must]  # type: ignore[union-attr]


def test_too_many_document_types_are_refused() -> None:
    with pytest.raises(RetrievalScopeError):
        RetrievalFilters(document_types=frozenset(f"t{i}" for i in range(11)))


@pytest.mark.parametrize("bad", ["", "x" * 65])
def test_invalid_document_type_strings_are_refused(bad: str) -> None:
    with pytest.raises(RetrievalScopeError):
        RetrievalFilters(document_types=frozenset({bad}))


def test_no_filters_gives_only_the_scope_conditions() -> None:
    assert keys(scope().qdrant_filter()) == ["org_id", "is_current", "document_id"]


def test_filters_are_appended_after_the_scope_conditions() -> None:
    flt = scope().qdrant_filter(
        RetrievalFilters(document_types=frozenset({"policy"}), effective_on=date(2026, 6, 1))
    )
    assert keys(flt) == [
        "org_id",
        "is_current",
        "document_id",
        "document_type",
        "effective_date_int",
    ]


def test_the_effective_date_range_is_yyyymmdd() -> None:
    (condition,) = RetrievalFilters(effective_on=date(2026, 6, 1)).conditions()
    assert isinstance(condition, models.FieldCondition)
    assert condition.range == models.Range(lte=20260601)


def test_a_filter_cannot_remove_the_organization_condition() -> None:
    flt = scope().qdrant_filter(RetrievalFilters(document_types=frozenset({"policy"})))
    org = next(c for c in flt.must if c.key == "org_id")  # type: ignore[union-attr]
    assert org.match.value == str(ORG)  # type: ignore[union-attr]


def test_filters_do_not_change_the_readable_document_set() -> None:
    s = scope()
    s.qdrant_filter(RetrievalFilters(document_types=frozenset({"policy"})))
    assert s.document_ids == frozenset({DOC})


def test_an_empty_scope_still_refuses_even_with_filters() -> None:
    empty = RetrievalScope(org_id=ORG, user_id=uuid.uuid4(), document_ids=frozenset())
    with pytest.raises(RetrievalScopeError):
        empty.qdrant_filter(RetrievalFilters(document_types=frozenset({"policy"})))
