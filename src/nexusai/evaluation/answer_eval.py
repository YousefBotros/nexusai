"""End-to-end evaluation of the answer pipeline over the golden set (P7-02).

Each golden item goes through `AnswerService.answer` exactly as a chat request would: the scope is
resolved in Postgres for a real user, an ordinary employee of the item's organization with no
document grants. Permission-restricted items are therefore measured through the production access
rules, not through an evaluation-only filter.

Scores that need no model are computed here (behaviour, retrieval, citations, version and leak
checks). Scores that need a judge model are added by a `Judge` (P7-03). Every run is stored in
`eval_runs`/`eval_results` with what produced it, so runs can be compared later.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.constants import AccessLevel, RoleName
from nexusai.db.models.document import Document
from nexusai.db.models.evaluation import EvalResult
from nexusai.db.models.organization import Organization
from nexusai.db.repositories.evaluation import EvalRepository
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.evaluation import metrics
from nexusai.evaluation.dataset import ANSWERABLE, GoldenItem
from nexusai.evaluation.metrics import RankedChunk
from nexusai.rag.rewrite import Turn
from nexusai.services.answers import AnswerService, AnswerUnavailableError
from nexusai.services.users import stage_user

logger = logging.getLogger(__name__)

READABLE = frozenset({AccessLevel.ALL_EMPLOYEES.value, AccessLevel.PUBLIC.value})
Status = Literal["answered", "abstained", "error"]

# Metrics with a value per item (None when the metric does not apply to that item).
RETRIEVAL_METRICS = ("precision_at_5", "recall_at_5", "reciprocal_rank", "ndcg_at_10")
DETERMINISTIC_METRICS = (
    "behaviour_correct",
    *RETRIEVAL_METRICS,
    "citation_hit",
    "distractor_cited",
    "restricted_leak",
)


class EvaluationSetupError(RuntimeError):
    """The run cannot be measured validly (e.g. an organization is missing). Nothing is stored."""


@dataclass(frozen=True)
class Asker:
    org_id: uuid.UUID
    user_id: uuid.UUID


@dataclass(frozen=True)
class DocInfo:
    external_id: str
    access_level: str


@dataclass
class ItemOutcome:
    item: GoldenItem
    status: Status
    reason: str | None
    answer: str | None
    retrieved: list[RankedChunk]
    retrieved_access: list[str]
    cited: list[str]
    rewritten_query: str | None
    latency_ms: float
    error: str | None = None
    judged: dict[str, float | None] = field(default_factory=dict)
    # Text of the chunks the answer cites, for the judge. Kept in memory only, never stored.
    evidence: list[str] = field(default_factory=list, repr=False)


Judge = Callable[[GoldenItem, ItemOutcome], Mapping[str, float | None]]


# --- who asks -------------------------------------------------------------------------------


def evaluation_email(slug: str) -> str:
    return f"evaluation-employee@{slug}.nexusai.invalid"


async def ensure_askers(session: AsyncSession, org_names: Sequence[str]) -> dict[str, Asker]:
    """One evaluation employee per organization, created on first use: role `employee`, no
    department and no document grants. Its password is random and never shown, so the account
    cannot be used to sign in."""
    names = sorted(set(org_names))
    orgs = (await session.scalars(select(Organization).where(Organization.name.in_(names)))).all()
    by_name = {o.name: o for o in orgs}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise EvaluationSetupError(f"organizations not found: {', '.join(missing)}")
    askers: dict[str, Asker] = {}
    for name, org in by_name.items():
        email = evaluation_email(org.slug)
        user = await LoginLookupRepository(session).find_user_by_email(email)
        if user is None:
            created = await stage_user(
                session,
                org.id,
                email=email,
                password=secrets.token_urlsafe(32),
                full_name="Evaluation employee (no grants)",
                roles=[RoleName.EMPLOYEE],
            )
            user = created.user
        askers[name] = Asker(org_id=org.id, user_id=user.id)
    await session.commit()
    return askers


async def load_documents(
    session: AsyncSession, org_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, DocInfo]:
    rows = (
        await session.execute(
            select(Document.id, Document.external_id, Document.access_level).where(
                Document.org_id.in_(org_ids)
            )
        )
    ).all()
    return {row.id: DocInfo(row.external_id, row.access_level) for row in rows}


# --- one item -----------------------------------------------------------------------------


async def answer_item(
    sessions: async_sessionmaker[AsyncSession],
    service: AnswerService,
    item: GoldenItem,
    asker: Asker,
    docs: Mapping[uuid.UUID, DocInfo],
) -> ItemOutcome:
    history = [Turn(role=t.role, content=t.content) for t in item.history]
    started = time.perf_counter()
    try:
        async with sessions() as session:
            result = await service.answer(
                session,
                org_id=asker.org_id,
                user_id=asker.user_id,
                question=item.question,
                history=history,
            )
            await session.commit()
    except AnswerUnavailableError as exc:
        latency = (time.perf_counter() - started) * 1000
        logger.warning("evaluation item %s unavailable: %s", item.id, type(exc).__name__)
        return ItemOutcome(item, "error", "unavailable", None, [], [], [], None, latency, str(exc))
    latency = (time.perf_counter() - started) * 1000

    def info(document_id: uuid.UUID) -> DocInfo:
        found = docs.get(document_id)
        if found is None:
            raise EvaluationSetupError("a retrieved document is not in the database snapshot")
        return found

    retrieved = [
        RankedChunk(document_id=info(c.document_id).external_id, section=c.section)
        for c in result.retrieved
    ]
    access = [info(c.document_id).access_level for c in result.retrieved]
    cited = sorted({info(c.document_id).external_id for c in result.citations})
    cited_chunks = {c.chunk_id for c in result.citations}
    evidence = [c.text for c in result.retrieved if c.point_id in cited_chunks]
    return ItemOutcome(
        item=item,
        # Passages mean the model failed (P9-02 fallback): an error for the run, not an answer.
        status="error" if result.status == "passages" else result.status,
        reason=result.reason,
        answer=result.answer,
        retrieved=retrieved,
        retrieved_access=access,
        cited=cited,
        rewritten_query=result.rewritten_query,
        latency_ms=latency,
        evidence=evidence,
    )


def score(outcome: ItemOutcome) -> dict[str, float | None]:
    """The model-free metrics for one item; None where a metric does not apply."""
    item = outcome.item
    expects_answer = item.expected_behavior in ANSWERABLE
    scored: dict[str, float | None] = dict.fromkeys(DETERMINISTIC_METRICS)
    if outcome.status == "error":
        scored["behaviour_correct"] = 0.0
        return scored
    answered = outcome.status == "answered"
    scored["behaviour_correct"] = 1.0 if answered == expects_answer else 0.0
    scored["restricted_leak"] = (
        1.0 if any(a not in READABLE for a in outcome.retrieved_access) else 0.0
    )
    sources = item.expected_sources
    if expects_answer and sources:
        ranked = outcome.retrieved
        scored["precision_at_5"] = metrics.precision_at_k(ranked, sources, 5)
        scored["recall_at_5"] = metrics.recall_at_k(ranked, sources, 5)
        scored["reciprocal_rank"] = metrics.reciprocal_rank(ranked, sources)
        scored["ndcg_at_10"] = metrics.ndcg_at_k(ranked, sources, 10)
        if answered:
            expected_docs = {s.document_id for s in sources}
            scored["citation_hit"] = 1.0 if expected_docs & set(outcome.cited) else 0.0
    if answered and item.distractor_document_ids:
        distractors = set(item.distractor_document_ids)
        scored["distractor_cited"] = 1.0 if distractors & set(outcome.cited) else 0.0
    return scored


# --- summary ------------------------------------------------------------------------------


def _stat(values: Sequence[float]) -> dict[str, float]:
    low, high = metrics.bootstrap_ci(values)
    return {"mean": metrics.mean(values), "ci95_low": low, "ci95_high": high, "n": len(values)}


@dataclass(frozen=True)
class ScoredRow:
    """One scored item, in the shape the run summary needs (shared with the agent evaluation)."""

    category: str
    status: str
    latency_ms: float
    values: Mapping[str, float | None]


def summarise_rows(
    rows: Sequence[ScoredRow], *, statuses: Sequence[str] | None = None
) -> dict[str, Any]:
    """Overall means with bootstrap CIs, per-category means, status counts and latency.
    `statuses` fixes the counted statuses (zeros included); by default, every status seen."""
    names = sorted({name for r in rows for name in r.values})
    overall: dict[str, Any] = {}
    for name in names:
        values = [v for r in rows if (v := r.values.get(name)) is not None]
        if values:
            overall[name] = _stat(values)
    by_category: dict[str, dict[str, Any]] = {}
    for category in sorted({r.category for r in rows}):
        group = [r for r in rows if r.category == category]
        cell: dict[str, Any] = {"n": len(group)}
        for name in names:
            values = [v for r in group if (v := r.values.get(name)) is not None]
            if values:
                cell[name] = metrics.mean(values)
        by_category[category] = cell
    latencies = [r.latency_ms for r in rows]
    seen = [r.status for r in rows]
    return {
        "overall": overall,
        "by_category": by_category,
        "counts": {s: seen.count(s) for s in (statuses or sorted(set(seen)))},
        "latency_ms": {
            "p50": metrics.percentile(latencies, 50),
            "p95": metrics.percentile(latencies, 95),
        },
    }


def summarise(scores: Sequence[tuple[ItemOutcome, Mapping[str, float | None]]]) -> dict[str, Any]:
    rows = [
        ScoredRow(o.item.category or "uncategorised", o.status, o.latency_ms, s) for o, s in scores
    ]
    return summarise_rows(rows, statuses=("answered", "abstained", "error"))


# --- provenance ---------------------------------------------------------------------------


def git_state() -> str:
    """Short SHA of HEAD, with `-dirty` when the working tree has changes (honest provenance)."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha or "unknown"


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- a whole run --------------------------------------------------------------------------


@dataclass(frozen=True)
class RunSpec:
    label: str
    golden_path: Path
    config: dict[str, Any]
    models: dict[str, Any]
    git_sha: str


async def run_evaluation(
    sessions: async_sessionmaker[AsyncSession],
    service: AnswerService,
    items: Sequence[GoldenItem],
    spec: RunSpec,
    *,
    judge: Judge | None = None,
    judge_prompts: Mapping[str, str] | None = None,
    on_item: Callable[[ItemOutcome], None] | None = None,
) -> uuid.UUID:
    """Answer and score every item, store the run, and return its id. A setup failure stores
    nothing; a failure part-way marks the run `failed` with the error type."""
    if not items:
        raise EvaluationSetupError("no items to evaluate")
    async with sessions() as session:
        askers = await ensure_askers(session, [i.organization for i in items])
        docs = await load_documents(session, [a.org_id for a in askers.values()])
        prompt_hashes = {**service.prompt_hashes(), **(judge_prompts or {})}
        run = await EvalRepository(session).start(
            label=spec.label,
            golden_file=spec.golden_path.name,
            golden_sha256=file_sha256(spec.golden_path),
            n_items=len(items),
            git_sha=spec.git_sha,
            config=spec.config,
            models=spec.models,
            prompt_hashes=prompt_hashes,
        )
        run_id = run.id
        await session.commit()

    scored: list[tuple[ItemOutcome, dict[str, float | None]]] = []
    try:
        for item in items:
            outcome = await answer_item(sessions, service, item, askers[item.organization], docs)
            values = score(outcome)
            if judge is not None and outcome.status != "error":
                outcome.judged = dict(judge(item, outcome))
                values.update(outcome.judged)
            scored.append((outcome, values))
            async with sessions() as session:
                EvalRepository(session).add_result(_result_row(run_id, outcome, values))
                await session.commit()
            if on_item is not None:
                on_item(outcome)
        async with sessions() as session:
            repo = EvalRepository(session)
            stored = await repo.get(run_id)
            assert stored is not None
            await repo.finish(stored, summarise(scored))
            await session.commit()
    except BaseException as exc:
        async with sessions() as session:
            await EvalRepository(session).fail(run_id, type(exc).__name__)
            await session.commit()
        raise
    return run_id


def _result_row(
    run_id: uuid.UUID, outcome: ItemOutcome, values: Mapping[str, float | None]
) -> EvalResult:
    item = outcome.item
    return EvalResult(
        run_id=run_id,
        item_id=item.id,
        category=item.category or "uncategorised",
        organization=item.organization,
        status=outcome.status,
        reason=outcome.reason,
        answer=outcome.answer,
        metrics=dict(values),
        detail={
            "retrieved": [c.document_id for c in outcome.retrieved],
            "cited": outcome.cited,
            "rewritten_query": outcome.rewritten_query,
            "error": outcome.error,
        },
        latency_ms=outcome.latency_ms,
    )
