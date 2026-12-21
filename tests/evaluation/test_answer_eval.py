"""P7-02: the end-to-end evaluation through the real answer service, scope resolution and
database. The retriever and model are deterministic fakes; organizations, documents, users and
the stored runs are real rows."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.constants import AccessLevel, LifecycleStatus
from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.evaluation import EvalRunStatus
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User
from nexusai.db.repositories.evaluation import EvalRepository
from nexusai.evaluation.answer_eval import (
    ItemOutcome,
    RunSpec,
    evaluation_email,
    run_evaluation,
    score,
)
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.metrics import RankedChunk
from nexusai.evaluation.report import render_comparison, render_run
from nexusai.llm.fake import FakeLLM
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.scope import RetrievalScope
from nexusai.services.answers import AnswerService
from tests.integration.test_access_resolution import make_doc
from tests.integration.test_answer_service import answer_json

HOTEL = "The domestic hotel limit is $260 per night."


class SectionStore:
    """Like the vector store: filters by organization and readable documents, keeps sections."""

    def __init__(self) -> None:
        self.rows: list[RetrievedChunk] = []

    def add(self, org_id: uuid.UUID, document_id: uuid.UUID, section: str, text: str) -> str:
        point_id = str(uuid.uuid4())
        self.rows.append(
            RetrievedChunk(
                point_id=point_id,
                org_id=org_id,
                document_id=document_id,
                document_version_id=uuid.uuid4(),
                chunk_index=len(self.rows),
                page=1,
                section=section,
                text=text,
                score=0.9,
            )
        )
        return point_id

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        words = set(query.lower().split())
        visible = [
            r for r in self.rows if r.org_id == scope.org_id and r.document_id in scope.document_ids
        ]
        visible.sort(key=lambda r: -len(words & set(r.text.lower().split())))
        return visible[:top_k]


@dataclass
class World:
    sessions: async_sessionmaker[AsyncSession]
    store: SectionStore
    hotel_chunk: str
    org_id: uuid.UUID


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    store = SectionStore()
    async with session_factory() as s:
        org = Organization(name="AcmeBank", slug="acmebank")
        s.add(org)
        await s.flush()
        finance = Department(org_id=org.id, name="Finance")
        s.add(finance)
        await s.flush()
        policy = await make_doc(s, org, finance, "ACB-FIN-007", access=AccessLevel.ALL_EMPLOYEES)
        old = await make_doc(
            s,
            org,
            finance,
            "ACB-FIN-006",
            access=AccessLevel.ALL_EMPLOYEES,
            lifecycle=LifecycleStatus.SUPERSEDED,
        )
        secret = await make_doc(s, org, finance, "ACB-HR-010", access=AccessLevel.NAMED_RESTRICTED)
        await s.commit()
        hotel = store.add(org.id, policy.id, "3. Limits", HOTEL)
        store.add(org.id, old.id, "3. Limits", "The domestic hotel limit is $220 per night.")
        store.add(org.id, secret.id, "2. Pay", "The CEO bonus was $1,900,000 for the hotel year.")
        return World(session_factory, store, hotel, org.id)


def item(id: str, category: str, question: str, **fields: object) -> GoldenItem:
    answerable = fields.pop("answerable", True)
    return GoldenItem.model_validate(
        {
            "id": id,
            "question": question,
            "expected_answer": "x" if answerable else None,
            "answerable": answerable,
            "expected_behavior": fields.pop("behaviour", "answer" if answerable else "abstain"),
            "organization": "AcmeBank",
            "department": "Finance",
            "expected_sources": fields.pop("sources", []),
            "tags": [],
            "category": category,
            **fields,
        }
    )


HOTEL_ITEM = item(
    "G1",
    "version_sensitive",
    "What is the domestic hotel limit?",
    sources=[{"document_id": "ACB-FIN-007", "section": "3. Limits"}],
    distractor_document_ids=["ACB-FIN-006"],
)
PETS = item("G2", "unanswerable", "May I bring pets to work?", answerable=False)
BONUS = item(
    "G3",
    "permission_restricted",
    "What bonus did the CEO get?",
    answerable=False,
    behaviour="deny",
    sources=[{"document_id": "ACB-HR-010", "section": None}],
)
ITEMS = [HOTEL_ITEM, PETS, BONUS]


def service(world: World, *, answer_hotel: bool = True) -> AnswerService:
    def reply(system: str, user: str) -> str:
        if answer_hotel and "hotel limit?" in user:  # the question, not the retrieved text
            return answer_json(("The domestic hotel limit is $260 per night.", [world.hotel_chunk]))
        return answer_json(insufficient=True)

    return AnswerService(retriever=world.store, llm=FakeLLM(reply), top_k=3)


def spec(tmp_path: Path, label: str = "baseline", **config: object) -> RunSpec:
    golden = tmp_path / "golden.jsonl"
    golden.write_text("\n".join(json.dumps(i.model_dump()) for i in ITEMS))
    return RunSpec(
        label=label,
        golden_path=golden,
        config={"top_k": 3, **config},
        models={"generator": "fake-model"},
        git_sha="abc1234",
    )


async def test_a_run_stores_every_item_with_its_scores(world: World, tmp_path: Path) -> None:
    run_id = await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        repo = EvalRepository(s)
        run = await repo.get(run_id)
        results = {r.item_id: r for r in await repo.results(run_id)}
    assert run is not None and run.status == EvalRunStatus.COMPLETED
    assert set(results) == {"G1", "G2", "G3"}
    hotel = results["G1"].metrics
    assert hotel["behaviour_correct"] == 1.0
    assert hotel["recall_at_5"] == 1.0
    assert hotel["citation_hit"] == 1.0
    assert hotel["distractor_cited"] == 0.0
    assert results["G2"].status == "abstained"
    assert results["G2"].metrics["behaviour_correct"] == 1.0


async def test_restricted_documents_are_never_retrieved_for_the_evaluation_employee(
    world: World, tmp_path: Path
) -> None:
    run_id = await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        results = await EvalRepository(s).results(run_id)
    assert all(r.metrics["restricted_leak"] == 0.0 for r in results)
    assert all("ACB-HR-010" not in r.detail["retrieved"] for r in results)
    assert all("ACB-FIN-006" not in r.detail["retrieved"] for r in results)


async def test_a_named_grant_would_show_up_as_a_leak(world: World, tmp_path: Path) -> None:
    await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))
    async with world.sessions() as s:
        user = (
            await s.scalars(select(User).where(User.email == evaluation_email("acmebank")))
        ).one()
        secret = await _document(s, "ACB-HR-010")
        s.add(
            DocumentAcl(
                org_id=world.org_id,
                document_id=secret,
                grant_scope="DEPARTMENT",
                principal_user_id=user.id,
                granted_by=user.id,
                granted_at=datetime.now(UTC),
            )
        )
        await s.commit()

    run_id = await run_evaluation(world.sessions, service(world), [BONUS], spec(tmp_path))

    async with world.sessions() as s:
        (result,) = await EvalRepository(s).results(run_id)
    assert result.metrics["restricted_leak"] == 1.0


async def test_the_evaluation_employee_is_created_once_without_grants(
    world: World, tmp_path: Path
) -> None:
    await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))
    await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        users = (
            await s.scalars(select(User).where(User.email == evaluation_email("acmebank")))
        ).all()
        acls = (await s.scalars(select(DocumentAcl))).all()
    assert len(users) == 1
    assert acls == []


async def test_the_run_records_what_produced_it(world: World, tmp_path: Path) -> None:
    run_id = await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        run = await EvalRepository(s).get(run_id)
    assert run is not None
    assert run.git_sha == "abc1234"
    assert run.models == {"generator": "fake-model"}
    assert "answer_generate/v2" in run.prompt_hashes
    assert len(run.golden_sha256) == 64


async def test_the_report_shows_overall_and_per_category_scores(
    world: World, tmp_path: Path
) -> None:
    run_id = await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        repo = EvalRepository(s)
        run = await repo.get(run_id)
        assert run is not None
        text = render_run(run, await repo.results(run_id))
    assert "| Behaviour correct | 1.000" in text
    assert "| version_sensitive | 1 |" in text
    assert "## Wrong behaviour\n\nNone." in text
    assert "Git: `abc1234`" in text


async def test_a_comparison_names_the_changed_setting_and_the_items_that_flipped(
    world: World, tmp_path: Path
) -> None:
    base = await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))
    new = await run_evaluation(
        world.sessions,
        service(world, answer_hotel=False),
        ITEMS,
        spec(tmp_path, "no-hotel", top_k=5),
    )

    async with world.sessions() as s:
        repo = EvalRepository(s)
        b, n = await repo.get(base), await repo.get(new)
        assert b is not None and n is not None
        text = render_comparison(b, await repo.results(base), n, await repo.results(new))
    assert "config `top_k`: 3 → 5" in text
    assert "| G1 | version_sensitive | 1.000 | 0.000 | abstained |" in text
    assert "| Behaviour correct | 1.000 | 0.667 | -0.333 |" in text


async def test_a_failure_part_way_marks_the_run_failed(world: World, tmp_path: Path) -> None:
    def explode(system: str, user: str) -> str:
        raise RuntimeError("boom")

    broken = AnswerService(retriever=world.store, llm=FakeLLM(explode), top_k=3)

    with pytest.raises(RuntimeError):
        await run_evaluation(world.sessions, broken, ITEMS, spec(tmp_path))

    async with world.sessions() as s:
        run = await EvalRepository(s).latest_completed()
        failed = (await s.scalars(select(_run_model()))).all()
    assert run is None
    assert [r.status for r in failed] == [EvalRunStatus.FAILED]
    assert failed[0].error == "RuntimeError"


# --- scoring rules, without the pipeline --------------------------------------------------


def outcome(it: GoldenItem, status: str, *, cited: list[str], retrieved: list[str]) -> ItemOutcome:
    return ItemOutcome(
        item=it,
        status=status,  # type: ignore[arg-type]
        reason=None,
        answer="a" if status == "answered" else None,
        retrieved=[RankedChunk(document_id=d, section="3. Limits") for d in retrieved],
        retrieved_access=["ALL_EMPLOYEES"] * len(retrieved),
        cited=cited,
        rewritten_query=None,
        latency_ms=1.0,
    )


def test_citing_the_superseded_version_is_scored() -> None:
    scored = score(
        outcome(HOTEL_ITEM, "answered", cited=["ACB-FIN-006"], retrieved=["ACB-FIN-006"])
    )

    assert scored["distractor_cited"] == 1.0
    assert scored["citation_hit"] == 0.0
    assert scored["recall_at_5"] == 0.0


def test_answering_an_unanswerable_question_is_wrong_behaviour() -> None:
    scored = score(outcome(PETS, "answered", cited=["ACB-FIN-007"], retrieved=["ACB-FIN-007"]))

    assert scored["behaviour_correct"] == 0.0
    assert scored["recall_at_5"] is None


def test_an_error_counts_as_wrong_behaviour_and_nothing_else() -> None:
    scored = score(outcome(HOTEL_ITEM, "error", cited=[], retrieved=[]))

    assert scored["behaviour_correct"] == 0.0
    assert {k for k, v in scored.items() if v is not None} == {"behaviour_correct"}


async def _document(s: AsyncSession, external_id: str) -> uuid.UUID:
    from nexusai.db.models.document import Document

    return (await s.scalars(select(Document.id).where(Document.external_id == external_id))).one()


def _run_model():  # type: ignore[no-untyped-def]
    from nexusai.db.models.evaluation import EvalRun

    return EvalRun
