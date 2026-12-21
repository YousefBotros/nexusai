"""P9-03: the retrieval cache through the real answer pipeline and the real scope resolution.

The retriever is the fake vector store of the answer-service tests, counting its searches.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc, make_user, org_and_depts
from tests.integration.test_answer_service import FakeStore, answer_json

from nexusai.cache import Cache, MemoryStore
from nexusai.core.constants import AccessLevel, GrantScope, RoleName
from nexusai.llm.base import LLMUnavailable
from nexusai.llm.fake import FakeLLM
from nexusai.services.access import grant_document_access
from nexusai.services.answers import AnswerService

Q = "What is the hotel limit?"


def service(store: FakeStore, cache: Cache, replies: int = 4, **kw) -> AnswerService:  # type: ignore[no-untyped-def]
    llm = FakeLLM([answer_json(("Limit.", ["?"]))] * replies)
    return AnswerService(retriever=store, llm=llm, cache=cache, **kw)


async def org_with_docs(session: AsyncSession, slug: str):  # type: ignore[no-untyped-def]
    org, d = await org_and_depts(session, slug)
    admin = await make_user(session, org, None, f"admin@{slug}.test", [RoleName.ORG_ADMIN])
    hr = await make_user(session, org, d["HR"], f"hr@{slug}.test", [RoleName.EMPLOYEE])
    hr2 = await make_user(session, org, d["HR"], f"hr2@{slug}.test", [RoleName.EMPLOYEE])
    fin = await make_user(session, org, d["Finance"], f"fin@{slug}.test", [RoleName.EMPLOYEE])
    public = await make_doc(session, org, d["HR"], "POL-1", access=AccessLevel.ALL_EMPLOYEES)
    secret = await make_doc(session, org, d["HR"], "HR-N1", access=AccessLevel.NAMED_RESTRICTED)
    await grant_document_access(
        session,
        org_id=org.id,
        document_id=secret.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        department_id=d["HR"].id,
    )
    store = FakeStore()
    store.add(org.id, public.id, "The hotel limit is 5000 EGP.")
    store.add(org.id, secret.id, "HR-only: the hotel limit for directors is 9000 EGP.")
    return org, (hr, hr2, fin), store


async def test_a_repeated_question_is_searched_once(session: AsyncSession) -> None:
    org, (hr, _, _), store = await org_with_docs(session, "rc-repeat")
    svc = service(store, Cache(MemoryStore()))

    for _ in range(2):
        await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)

    assert store.calls == 1


async def test_colleagues_with_the_same_permissions_share_the_entry(session: AsyncSession) -> None:
    org, (hr, hr2, _), store = await org_with_docs(session, "rc-share")
    svc = service(store, Cache(MemoryStore()))

    await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)
    second = await svc.answer(session, org_id=org.id, user_id=hr2.id, question=Q)

    assert store.calls == 1
    assert len(second.retrieved) == 2


async def test_a_narrower_scope_never_receives_a_wider_scopes_entry(session: AsyncSession) -> None:
    org, (hr, _, fin), store = await org_with_docs(session, "rc-scope")
    svc = service(store, Cache(MemoryStore()))

    await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)
    narrow = await svc.answer(session, org_id=org.id, user_id=fin.id, question=Q)

    assert store.calls == 2
    assert [c.text for c in narrow.retrieved] == ["The hotel limit is 5000 EGP."]


async def test_an_index_write_invalidates_cached_results(session: AsyncSession) -> None:
    org, (hr, _, _), store = await org_with_docs(session, "rc-gen")
    cache = Cache(MemoryStore())
    svc = service(store, cache)

    await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)
    cache.bump_generation()  # what HybridIndex does after every write
    await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)

    assert store.calls == 2


async def test_a_result_ranked_without_the_reranker_is_not_cached(session: AsyncSession) -> None:
    class DownReranker:
        def rerank(self, query, documents, *, top_n):  # type: ignore[no-untyped-def]
            raise LLMUnavailable("down")

    org, (hr, _, _), store = await org_with_docs(session, "rc-rerank")
    svc = service(store, Cache(MemoryStore()), reranker=DownReranker(), top_k=2, candidates=2)

    for _ in range(2):
        await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q)

    assert store.calls == 2


async def test_without_a_working_cache_every_question_is_still_answered(
    session: AsyncSession,
) -> None:
    from tests.unit.test_cache import DownStore

    org, (hr, _, _), store = await org_with_docs(session, "rc-down")
    svc = service(store, Cache(DownStore()))

    results = [await svc.answer(session, org_id=org.id, user_id=hr.id, question=Q) for _ in "ab"]

    assert store.calls == 2
    assert all(len(r.retrieved) == 2 for r in results)
