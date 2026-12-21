"""RetrievalScope: the only object that authorizes what a retrieval may read.

Built from verified identity and PostgreSQL access rules (ADR-0012). It is never constructed from
request text. Every retriever requires one, and the Qdrant filter it produces always includes the
organization, the current-version flag, and the set of document IDs the user may read. Optional
RetrievalFilters can only narrow that set; they can never widen it.

Fail-closed rules:
* A missing or malformed organization or user raises RetrievalScopeError.
* A scope with no readable documents returns no results without querying the vector store.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from qdrant_client import models
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import LifecycleStatus, Permission
from nexusai.db.repositories.user import UserRepository
from nexusai.services.access import DEFAULT_LIFECYCLES, readable_document_ids


class RetrievalScopeError(ValueError):
    """A retrieval was attempted without a valid, verified scope, or with an invalid filter."""


MAX_DOCUMENT_TYPES = 10


@dataclass(frozen=True)
class RetrievalFilters:
    """Optional narrowing applied on top of the scope.

    Requires collections whose payload carries `document_type` and `effective_date_int`
    (staging and later collections; see the ADR-0003 amendment). When `effective_on` is set, a
    document with no effective date is excluded: the fail-closed choice.
    """

    document_types: frozenset[str] = frozenset()
    effective_on: date | None = None

    def __post_init__(self) -> None:
        if len(self.document_types) > MAX_DOCUMENT_TYPES:
            raise RetrievalScopeError(
                f"at most {MAX_DOCUMENT_TYPES} document types may be filtered"
            )
        if not all(isinstance(t, str) and 0 < len(t) <= 64 for t in self.document_types):
            raise RetrievalScopeError("document types must be short non-empty strings")

    def conditions(self) -> list[models.Condition]:
        out: list[models.Condition] = []
        if self.document_types:
            out.append(
                models.FieldCondition(
                    key="document_type", match=models.MatchAny(any=sorted(self.document_types))
                )
            )
        if self.effective_on is not None:
            day = self.effective_on
            out.append(
                models.FieldCondition(
                    key="effective_date_int",
                    range=models.Range(lte=day.year * 10000 + day.month * 100 + day.day),
                )
            )
        return out


@dataclass(frozen=True)
class RetrievalScope:
    org_id: uuid.UUID
    user_id: uuid.UUID
    document_ids: frozenset[uuid.UUID]

    def __post_init__(self) -> None:
        if not isinstance(self.org_id, uuid.UUID):
            raise RetrievalScopeError("organization scope is required")
        if not isinstance(self.user_id, uuid.UUID):
            raise RetrievalScopeError("user scope is required")
        if not all(isinstance(doc, uuid.UUID) for doc in self.document_ids):
            raise RetrievalScopeError("document scope must contain only identifiers")

    @property
    def is_empty(self) -> bool:
        return not self.document_ids

    def qdrant_filter(self, filters: RetrievalFilters | None = None) -> models.Filter:
        """The mandatory filter for every dense and sparse query.

        Scope conditions come first and cannot be removed. Optional filters are appended.
        """
        if self.is_empty:
            raise RetrievalScopeError("an empty scope must not reach the vector store")
        must: list[models.Condition] = [
            models.FieldCondition(key="org_id", match=models.MatchValue(value=str(self.org_id))),
            models.FieldCondition(key="is_current", match=models.MatchValue(value=True)),
            models.FieldCondition(
                key="document_id",
                match=models.MatchAny(any=sorted(str(doc) for doc in self.document_ids)),
            ),
        ]
        if filters is not None:
            must.extend(filters.conditions())
        return models.Filter(must=must)


async def resolve_scope(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
    lifecycles: Iterable[LifecycleStatus] = DEFAULT_LIFECYCLES,
) -> RetrievalScope:
    """Build a scope from PostgreSQL access rules. Refuses to run without an organization."""
    if org_id is None:
        raise RetrievalScopeError("organization scope is required; refusing unscoped retrieval")
    if user_id is None:
        raise RetrievalScopeError("user scope is required")
    # Fail closed (P5-02): without documents:read the caller can read nothing, whatever the
    # document access levels would otherwise allow.
    permissions = await UserRepository(session, org_id).permissions_of(user_id)
    if Permission.DOCUMENTS_READ.value not in permissions:
        return RetrievalScope(org_id=org_id, user_id=user_id, document_ids=frozenset())
    readable = await readable_document_ids(
        session, org_id=org_id, user_id=user_id, lifecycles=lifecycles
    )
    return RetrievalScope(org_id=org_id, user_id=user_id, document_ids=frozenset(readable))
