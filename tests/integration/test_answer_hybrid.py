"""Answer path with hybrid candidates and optional reranking, against the real database.

Retrieval and reranking are deterministic fakes. The scope, titles, citation verification and
abstention are the production code. No provider is contacted.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc
from tests.integration.test_answer_service import FakeStore, answer_json, tenant

from nexusai.core.constants import AccessLevel
from nexusai.llm.fake import FakeLLM
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.hybrid import CollectionConfigError
from nexusai.rag.rerank import RerankResult
from nexusai.rag.scope import RetrievalScope
from nexusai.services.answers import AnswerService, AnswerUnavailableError


class RecordingStore(FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.requested_k: list[int] = []

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        self.requested_k.append(top_k)
        return super().search(query, scope, top_k=top_k)


class FakeReranker:
    def __init__(self, order: list[int] | None = None, error: Exception | None = None) -> None:
        self.order = order
        self.error = error
        self.seen: list[list[str]] = []

    def rerank(self, query: str, documents: list[str], *, top_n: int) -> list[RerankResult]:
        self.seen.append(list(documents))
        if self.error is not None:
            raise self.error
        order = self.order if self.order is not None else list(range(len(documents)))
        return [RerankResult(index=i, score=1.0 - n * 0.1) for n, i in enumerate(order[:top_n])]


async def three_chunks(session: AsyncSession, slug: str):  # type: ignore[no-untyped-def]
    org, depts, user = await tenant(session, slug)
    doc = await make_doc(session, org, depts["HR"], f"POL-{slug}", access=AccessLevel.ALL_EMPLOYEES)
    store = RecordingStore()
    a = store.add(org.id, doc.id, "Alpha: the hotel limit is 5000 EGP.", page=1)
    b = store.add(org.id, doc.id, "Beta: meal allowance is 300 EGP.", page=2)
    c = store.add(org.id, doc.id, "Gamma: flights need pre-approval.", page=3)
    return org, user, store, (a, b, c)


def ready() -> None:
    return None


async def test_the_retriever_is_asked_for_the_candidate_pool_when_reranking_is_on(
    session: AsyncSession,
) -> None:
    org, user, store, _ = await three_chunks(session, "rr-pool")
    reranker = FakeReranker()
    service = AnswerService(
        retriever=store,
        llm=FakeLLM([answer_json(("x", []), insufficient=True)]),
        top_k=2,
        candidates=5,
        reranker=reranker,
    )
    await service.answer(session, org_id=org.id, user_id=user.id, question="limits")
    assert store.requested_k == [5]
    assert len(reranker.seen) == 1 and len(reranker.seen[0]) == 3


async def test_reranked_indexes_map_to_the_correct_chunks(session: AsyncSession) -> None:
    org, user, store, (a, b, c) = await three_chunks(session, "rr-map")
    # The reranker puts the third candidate first, then the first one.
    reranker = FakeReranker(order=[2, 0, 1])
    llm = FakeLLM([answer_json(("Flights need pre-approval.", [c]))])
    service = AnswerService(retriever=store, llm=llm, top_k=2, candidates=5, reranker=reranker)
    result = await service.answer(session, org_id=org.id, user_id=user.id, question="flights")
    assert result.status == "answered"
    assert [cit.chunk_id for cit in result.citations] == [c]
    prompt = llm.calls[0][1]
    assert prompt.index(c) < prompt.index(a)  # the excerpt order follows the reranker
    assert b not in prompt  # only the top two reranked chunks reach the prompt


async def test_without_a_reranker_the_hybrid_order_is_used_and_no_reranker_is_called(
    session: AsyncSession,
) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "rr-off")
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP.", [a]))])
    service = AnswerService(retriever=store, llm=llm, top_k=2, candidates=5, reranker=None)
    result = await service.answer(session, org_id=org.id, user_id=user.id, question="hotel")
    assert store.requested_k == [2]
    assert [cit.chunk_id for cit in result.citations] == [a]


async def test_a_reranker_failure_falls_back_to_hybrid_order_and_still_answers(
    session: AsyncSession,
) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "rr-fail")
    reranker = FakeReranker(error=ConnectionError("provider down"))
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP.", [a]))])
    service = AnswerService(retriever=store, llm=llm, top_k=2, candidates=5, reranker=reranker)
    result = await service.answer(session, org_id=org.id, user_id=user.id, question="hotel")
    assert result.status == "answered"
    assert [cit.chunk_id for cit in result.citations] == [a]  # hybrid order: the first candidate


async def test_invalid_reranker_output_is_rejected_and_falls_back(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "rr-bad")
    reranker = FakeReranker(order=[1, 1])  # duplicate index: not a valid ranking
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP.", [a]))])
    service = AnswerService(retriever=store, llm=llm, top_k=2, candidates=5, reranker=reranker)
    result = await service.answer(session, org_id=org.id, user_id=user.id, question="hotel")
    assert result.status == "answered"
    assert [cit.chunk_id for cit in result.citations] == [a]


async def test_foreign_chunks_never_reach_the_reranker(session: AsyncSession) -> None:
    org, user, store, _ = await three_chunks(session, "rr-iso")
    other, other_depts, _ = await tenant(session, "rr-iso-other")
    other_doc = await make_doc(
        session, other, other_depts["HR"], "FOREIGN", access=AccessLevel.ALL_EMPLOYEES
    )
    store.add(other.id, other_doc.id, "FOREIGN-SECRET-FIGURE 99.")
    reranker = FakeReranker()
    service = AnswerService(
        retriever=store,
        llm=FakeLLM([answer_json(insufficient=True)]),
        top_k=2,
        candidates=5,
        reranker=reranker,
    )
    await service.answer(session, org_id=org.id, user_id=user.id, question="figure 99")
    assert all("FOREIGN-SECRET" not in d for batch in reranker.seen for d in batch)


async def test_an_incompatible_hybrid_collection_stops_the_answer_before_retrieval(
    session: AsyncSession,
) -> None:
    org, user, store, _ = await three_chunks(session, "rr-check")

    def refuse() -> None:
        raise CollectionConfigError("nexusai_documents_v2 does not exist")

    service = AnswerService(retriever=store, llm=FakeLLM([]), collection_check=refuse)
    with pytest.raises(AnswerUnavailableError):
        await service.answer(session, org_id=org.id, user_id=user.id, question="hotel")
    assert store.requested_k == []


async def test_the_collection_check_runs_once_per_service(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "rr-once")
    checks: list[int] = []

    def ok() -> None:
        checks.append(1)

    llm = FakeLLM([answer_json(("x", [a])), answer_json(("y", [a]))])
    service = AnswerService(retriever=store, llm=llm, collection_check=ok)
    await service.answer(session, org_id=org.id, user_id=user.id, question="q1")
    await service.answer(session, org_id=org.id, user_id=user.id, question="q2")
    assert len(checks) == 1


def test_candidates_must_cover_the_final_results() -> None:
    with pytest.raises(ValueError):
        AnswerService(retriever=FakeStore(), llm=FakeLLM([]), top_k=8, candidates=4)


async def test_abstention_and_citation_checks_still_apply_after_reranking(
    session: AsyncSession,
) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "rr-abst")
    llm = FakeLLM(
        [
            json.dumps(
                {
                    "claims": [{"text": "x", "citations": [{"chunk_id": str(uuid.uuid4())}]}],
                    "insufficient": False,
                }
            )
        ]
    )
    service = AnswerService(
        retriever=store, llm=llm, top_k=2, candidates=5, reranker=FakeReranker()
    )
    result = await service.answer(session, org_id=org.id, user_id=user.id, question="q")
    assert (result.status, result.reason) == ("abstained", "no_verified_citations")
