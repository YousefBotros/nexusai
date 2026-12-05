"""RetrievalScope: the only object that authorizes what a retrieval may read.

Built from verified identity and PostgreSQL access rules (ADR-0012). It is never constructed from
request text. Every retriever requires one, and the Qdrant filter it produces always includes the
organization, the current-version flag, and the set of document IDs the user may read.

Fail-closed rules:
* A missing or malformed organization or user raises RetrievalScopeError.
* A scope with no readable documents returns no results without querying the vector store.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from qdrant_client import models
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import LifecycleStatus
from nexusai.services.access import DEFAULT_LIFECYCLES, readable_document_ids


class RetrievalScopeError(ValueError):
    """A retrieval was attempted without a valid, verified scope."""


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

    def qdrant_filter(self) -> models.Filter:
        """The mandatory filter applied to every dense and sparse query."""
        if self.is_empty:
            raise RetrievalScopeError("an empty scope must not reach the vector store")
        return models.Filter(
            must=[
                models.FieldCondition(
                    key="org_id", match=models.MatchValue(value=str(self.org_id))
                ),
                models.FieldCondition(key="is_current", match=models.MatchValue(value=True)),
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchAny(any=sorted(str(doc) for doc in self.document_ids)),
                ),
            ]
        )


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
    readable = await readable_document_ids(
        session, org_id=org_id, user_id=user_id, lifecycles=lifecycles
    )
    return RetrievalScope(org_id=org_id, user_id=user_id, document_ids=frozenset(readable))
