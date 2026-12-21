"""Execute one leased ingestion job from stored bytes to searchable Qdrant points.

Reliability contract (see ADR-0006 and docs/reports/phase2-completion-report.md):

* A job is claimed in one transaction under a row lock. Only one worker can hold it.
* Every write that changes job state is fenced: it locks the row and checks that the caller is
  still the lease owner and the job is still RUNNING. A worker that lost its lease changes
  nothing and stops (LeaseLost).
* A heartbeat renews the lease while long external calls run. Those calls run in threads, so the
  event loop, and therefore the heartbeat, keeps running.
* Activation order: index the replacement, switch Qdrant current flags, then commit the
  relational state in one transaction. If the commit fails or ownership was lost, the Qdrant
  flags are restored so the previous version stays searchable.
* The database schedules retries: `next_retry_at` with bounded exponential backoff. Celery does
  not retry on its own. The dispatcher only sends eligible jobs.
* A job that has used all its attempts is failed, never dispatched again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.config import Settings, get_settings
from nexusai.core.constants import IngestionStatus, JobStatus
from nexusai.core.logging import bind_log_context, log_context
from nexusai.db.models.document import Document, DocumentVersion, IngestionJob
from nexusai.db.models.failed_task import FailedTask, FailedTaskKind
from nexusai.db.repositories.failed_task import FailedTaskRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.embeddings import (
    EmbeddingSettings,
    JinaEmbeddingClient,
    PermanentEmbeddingError,
)
from nexusai.ingestion.errors import ParseError
from nexusai.ingestion.hybrid_index import build_hybrid_index
from nexusai.ingestion.metadata import DocumentMetadata, detect_language
from nexusai.ingestion.pipeline import process_document
from nexusai.observability.usage import save_usage, usage_ledger
from nexusai.security.guardrails.injection import find_injection
from nexusai.storage import LocalObjectStorage

logger = logging.getLogger("nexusai.ingestion.worker")

TERMINAL = {JobStatus.SUCCEEDED.value, JobStatus.FAILED.value}


class RetryableIngestionError(RuntimeError):
    """A transient provider or infrastructure failure. The database schedules the retry."""


class PermanentIngestionError(RuntimeError):
    """A non-retryable input or configuration error."""


class LeaseLost(RuntimeError):
    """This worker no longer owns the job. It must stop and must not change the job."""


class EmbeddingClient(Protocol):
    def embed_passages(self, texts: list[str]) -> list[list[float]]: ...

    def close(self) -> None: ...


class IndexClient(Protocol):
    def ensure_collection(self) -> None: ...

    def upsert_chunks(
        self,
        metadata: DocumentMetadata,
        chunks: Sequence[DocumentChunk],
        vectors: Sequence[list[float]],
    ) -> object: ...

    def set_version_current(self, version_id: uuid.UUID, is_current: bool) -> None: ...

    def close(self) -> None: ...


EmbedderFactory = Callable[[Settings], EmbeddingClient]
IndexFactory = Callable[[Settings], IndexClient]


def retry_delay_seconds(attempts: int, *, base: int, cap: int) -> int:
    """Bounded exponential backoff: base * 2**(attempts-1), never above `cap`.

    Deterministic by design. Jitter is not added here, so schedules can be asserted exactly.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    return min(cap, base * (1 << min(attempts - 1, 30)))


def _utc(value: datetime) -> datetime:
    """Every stored timestamp is UTC. Some drivers (SQLite) return them without a timezone."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _log(event: str, **fields: object) -> None:
    logger.info(event, extra={k: str(v) for k, v in fields.items() if v is not None})


@dataclass
class Claim:
    job: IngestionJob
    version: DocumentVersion
    document: Document


async def _lock_owned_job(
    session: AsyncSession, job_id: uuid.UUID, owner: str
) -> IngestionJob | None:
    """Lock the job row and return it only if `owner` still holds a RUNNING lease."""
    job = await session.scalar(
        select(IngestionJob).where(IngestionJob.id == job_id).with_for_update()
    )
    if job is None or job.status != JobStatus.RUNNING.value or job.lease_owner != owner:
        return None
    return job


async def _fail_terminal(
    session: AsyncSession,
    job: IngestionJob,
    version: DocumentVersion | None,
    message: str,
    now: datetime,
    *,
    dead_letter: bool = True,
) -> None:
    """Close the job for good. Unless the document is gone (nothing left to replay), record a
    dead letter in the same transaction (P9-04), so the failure outlives a later retry."""
    if dead_letter:
        await FailedTaskRepository(session, job.org_id).add(
            FailedTask(
                kind=FailedTaskKind.INGESTION.value,
                reference_id=job.id,
                document_id=version.document_id if version is not None else None,
                error=message[:500],
                attempts=job.attempts,
            )
        )
    job.status = JobStatus.FAILED.value
    job.last_error = message[:500]
    job.lease_owner = None
    job.lease_expires_at = None
    job.next_retry_at = None
    job.finished_at = now
    if version is not None and not version.is_current:
        version.ingestion_status = IngestionStatus.FAILED.value


async def _claim_job(
    session: AsyncSession, job_id: uuid.UUID, settings: Settings, worker_id: str
) -> Claim | None:
    """Claim a job if it is eligible. Terminal or exhausted jobs are closed here, never leased."""
    now = datetime.now(UTC)
    job = await session.scalar(
        select(IngestionJob).where(IngestionJob.id == job_id).with_for_update(skip_locked=True)
    )
    if job is None or job.status in TERMINAL:
        return None
    if (
        job.status == JobStatus.RUNNING.value
        and job.lease_expires_at
        and _utc(job.lease_expires_at) > now
    ):
        return None  # another worker holds an active lease
    if (
        job.status == JobStatus.QUEUED.value
        and job.next_retry_at is not None
        and _utc(job.next_retry_at) > now
    ):
        return None  # not yet eligible for retry

    version = await session.scalar(
        select(DocumentVersion).where(
            DocumentVersion.id == job.document_version_id, DocumentVersion.org_id == job.org_id
        )
    )
    document = None
    if version is not None:
        document = await session.scalar(
            select(Document).where(
                Document.id == version.document_id, Document.org_id == job.org_id
            )
        )
    if version is None or document is None:
        await _fail_terminal(
            session, job, version, "document or version no longer exists", now, dead_letter=False
        )
        await session.commit()
        return None

    if job.attempts >= job.max_attempts:
        await _fail_terminal(session, job, version, "maximum attempts exhausted", now)
        await session.commit()
        _log("ingestion_exhausted", job_id=job.id, attempts=job.attempts)
        return None

    job.status = JobStatus.RUNNING.value
    job.attempts += 1
    job.lease_owner = worker_id
    job.lease_expires_at = now + timedelta(seconds=settings.ingestion_lease_seconds)
    job.next_retry_at = None
    job.last_error = None
    job.started_at = job.started_at or now
    job.finished_at = None
    if not version.is_current:
        version.ingestion_status = IngestionStatus.PROCESSING.value
    await session.commit()
    return Claim(job=job, version=version, document=document)


async def _set_stage(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    owner: str,
    stage: str,
    lease_seconds: int,
) -> None:
    async with factory() as session:
        job = await _lock_owned_job(session, job_id, owner)
        if job is None:
            raise LeaseLost(f"job {job_id} is no longer owned by {owner}")
        job.stage = stage
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        await session.commit()


async def _renew_lease(
    factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID, owner: str, lease_seconds: int
) -> bool:
    async with factory() as session:
        job = await _lock_owned_job(session, job_id, owner)
        if job is None:
            return False
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        await session.commit()
        return True


async def _heartbeat(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    owner: str,
    lease_seconds: int,
    lost: asyncio.Event,
) -> None:
    """Renew the lease every third of its duration. Stop when ownership is lost."""
    interval = max(0.05, lease_seconds / 3)
    while True:
        await asyncio.sleep(interval)
        try:
            renewed = await _renew_lease(factory, job_id, owner, lease_seconds)
        except Exception:  # a transient database error: keep trying until the lease expires
            logger.warning("lease renewal failed; retrying", extra={"job_id": str(job_id)})
            continue
        if not renewed:
            lost.set()
            _log("lease_lost", job_id=job_id, worker_id=owner)
            return


async def _finish_failure(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    version_id: uuid.UUID,
    owner: str,
    error: BaseException,
    *,
    permanent: bool,
    settings: Settings,
) -> str:
    """Record a failure under the lease. Returns 'retry_scheduled', 'failed' or 'lease_lost'."""
    now = datetime.now(UTC)
    async with factory() as session:
        job = await _lock_owned_job(session, job_id, owner)
        if job is None:
            return "lease_lost"
        version = await session.get(DocumentVersion, version_id)
        job.last_error = f"{type(error).__name__}: ingestion stage failed"[:500]
        job.lease_owner = None
        job.lease_expires_at = None
        if not permanent and job.attempts < job.max_attempts:
            delay = retry_delay_seconds(
                job.attempts,
                base=settings.ingestion_retry_base_seconds,
                cap=settings.ingestion_retry_max_seconds,
            )
            job.status = JobStatus.QUEUED.value
            job.stage = job.stage or "queued"
            job.next_retry_at = now + timedelta(seconds=delay)
            if version is not None and not version.is_current:
                version.ingestion_status = IngestionStatus.QUEUED.value
            await session.commit()
            _log(
                "ingestion_retry_scheduled",
                job_id=job_id,
                attempts=job.attempts,
                delay_seconds=delay,
            )
            return "retry_scheduled"
        await _fail_terminal(session, job, version, job.last_error, now)
        await session.commit()
        _log("ingestion_failed", job_id=job_id, attempts=job.attempts, permanent=permanent)
        return "failed"


async def _complete(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    version_id: uuid.UUID,
    document_id: uuid.UUID,
    owner: str,
    language: str | None,
    injection_patterns: Sequence[str] = (),
) -> None:
    """Commit success atomically: job SUCCEEDED, new version READY and current, old current RETIRED.

    Raises LeaseLost, having changed nothing, if the lease is no longer held.
    """
    now = datetime.now(UTC)
    async with factory() as session:
        job = await _lock_owned_job(session, job_id, owner)
        if job is None:
            raise LeaseLost(f"job {job_id} lost its lease before completion")
        version = await session.get(DocumentVersion, version_id)
        document = await session.get(Document, document_id)
        if version is None or document is None:
            raise RuntimeError("ingestion records disappeared before completion")
        for old in (
            await session.scalars(
                select(DocumentVersion).where(
                    DocumentVersion.document_id == document_id,
                    DocumentVersion.is_current.is_(True),
                    DocumentVersion.id != version_id,
                )
            )
        ).all():
            old.is_current = False
            old.ingestion_status = IngestionStatus.RETIRED.value
            old.retired_at = now
        # The partial unique index allows one current version per document. Flush the demotion
        # first, or the promotion below can reach the database before it and violate the index.
        await session.flush()
        version.ingestion_status = IngestionStatus.READY.value
        version.is_current = True
        version.indexed_at = now
        # Union with flags recorded earlier (the corpus manifest); retrieval labels these chunks.
        if injection_patterns:
            known = [str(p) for p in version.injection_patterns_matched or []]
            version.injection_patterns_matched = sorted({*known, *injection_patterns})
        if document.language in {None, "", "unknown"} and language is not None:
            document.language = language
        job.status = JobStatus.SUCCEEDED.value
        job.stage = "complete"
        job.finished_at = now
        job.lease_owner = None
        job.lease_expires_at = None
        job.next_retry_at = None
        job.last_error = None
        await session.commit()


async def _previous_current_ids(
    factory: async_sessionmaker[AsyncSession], document_id: uuid.UUID, version_id: uuid.UUID
) -> list[uuid.UUID]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(DocumentVersion.id).where(
                        DocumentVersion.document_id == document_id,
                        DocumentVersion.is_current.is_(True),
                        DocumentVersion.id != version_id,
                    )
                )
            ).all()
        )


def _default_embedder(settings: Settings) -> EmbeddingClient:
    return JinaEmbeddingClient(
        EmbeddingSettings(
            api_key=settings.jina_api_key,
            model=settings.jina_embed_model,
            dimensions=settings.jina_embed_dimensions,
            batch_size=settings.jina_embed_batch_size,
            base_url=settings.jina_base_url,
        )
    )


def _default_index(settings: Settings) -> IndexClient:
    # Dual write: the legacy collection and the hybrid v2 collection (see hybrid_index.py).
    return build_hybrid_index(settings)


async def process_ingestion_job(
    job_id: uuid.UUID,
    *,
    settings: Settings | None = None,
    embedder_factory: EmbedderFactory | None = None,
    index_factory: IndexFactory | None = None,
) -> str:
    """Run one job. Returns a short outcome string: succeeded, retry_scheduled, failed,
    failed_permanent, lease_lost, not_claimed.

    The embedding calls of the job are stored as usage of the document's organization (P8-02),
    whatever the outcome: a failed attempt spent its tokens too.
    """
    settings = settings or get_settings()
    with log_context():  # the job's org id stays inside this job
        async with usage_ledger(None) as usage:
            outcome = await _process_ingestion_job(
                job_id,
                settings=settings,
                embedder_factory=embedder_factory,
                index_factory=index_factory,
            )
    if usage:
        engine = create_engine(settings)
        try:
            await save_usage(create_session_factory(engine), usage)
        finally:
            await engine.dispose()
    return outcome


async def _process_ingestion_job(
    job_id: uuid.UUID,
    *,
    settings: Settings,
    embedder_factory: EmbedderFactory | None,
    index_factory: IndexFactory | None,
) -> str:
    owner = f"worker-{uuid.uuid4().hex[:12]}"
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    storage = LocalObjectStorage(Path(settings.storage_root))
    index = (index_factory or _default_index)(settings)
    embedder: EmbeddingClient | None = None
    heartbeat: asyncio.Task[None] | None = None
    lost = asyncio.Event()
    flags_switched = False
    previous_ids: list[uuid.UUID] = []
    version_was_current = False
    try:
        async with factory() as session:
            claim = await _claim_job(session, job_id, settings, owner)
        if claim is None:
            return "not_claimed"
        job, version, document = claim.job, claim.version, claim.document
        bind_log_context(org_id=document.org_id)
        version_was_current = version.is_current
        context = {
            "job_id": job.id,
            "document_id": document.id,
            "version_id": version.id,
            "org_id": document.org_id,
            "worker_id": owner,
            "attempt": job.attempts,
        }
        _log("ingestion_started", **context)
        heartbeat = asyncio.create_task(
            _heartbeat(factory, job.id, owner, settings.ingestion_lease_seconds, lost)
        )
        try:
            if not settings.jina_api_key:
                raise PermanentIngestionError("JINA_API_KEY is not configured")
            if settings.chunking_strategy not in {"recursive", "structure"}:
                raise PermanentIngestionError("unsupported chunking strategy")
            if not version.storage_key:
                raise PermanentIngestionError("version has no stored file")
            try:
                with storage.open(version.storage_key) as source:
                    content = source.read()
            except FileNotFoundError as exc:
                raise PermanentIngestionError("stored file is missing") from exc

            await _set_stage(
                factory, job.id, owner, "parse_clean_chunk", settings.ingestion_lease_seconds
            )
            processed = await asyncio.to_thread(
                process_document,
                version.filename,
                content,
                strategy=settings.chunking_strategy,  # type: ignore[arg-type]
            )
            if not processed.chunks:
                raise PermanentIngestionError("document produced no searchable chunks")
            language = detect_language(processed.document)
            metadata = DocumentMetadata(
                title=document.title,
                document_type=document.document_type,
                department_id=document.department_id,
                language=language or document.language,
                effective_date=document.effective_date,
                version_number=version.version_number,
                org_id=document.org_id,
                document_id=document.id,
                document_version_id=version.id,
                access_level=document.access_level,
                classification=document.classification,
                is_current=version.is_current,
            )

            await _set_stage(factory, job.id, owner, "embed", settings.ingestion_lease_seconds)
            embedder = (embedder_factory or _default_embedder)(settings)
            texts = [chunk.text for chunk in processed.chunks]
            vectors = await asyncio.to_thread(embedder.embed_passages, texts)
            if lost.is_set():
                raise LeaseLost("lease lost during embedding")

            await _set_stage(
                factory, job.id, owner, "qdrant_upsert", settings.ingestion_lease_seconds
            )
            await asyncio.to_thread(index.ensure_collection)
            await asyncio.to_thread(index.upsert_chunks, metadata, processed.chunks, vectors)
            if lost.is_set():
                raise LeaseLost("lease lost during vector upsert")

            # New points exist. Only now switch the current flags, so readers never see a gap.
            previous_ids = await _previous_current_ids(factory, document.id, version.id)
            await asyncio.to_thread(index.set_version_current, version.id, True)
            flags_switched = True
            for previous in previous_ids:
                await asyncio.to_thread(index.set_version_current, previous, False)

            patterns = sorted({p for c in processed.chunks for p in find_injection(c.text)})
            await _complete(factory, job.id, version.id, document.id, owner, language, patterns)
            _log(
                "ingestion_succeeded",
                **context,
                chunks=len(processed.chunks),
                injection_patterns=patterns,
            )
            return "succeeded"
        except LeaseLost:
            logger.warning("ingestion stopped: lease lost", extra={"job_id": str(job.id)})
            await _restore_flags(
                index, flags_switched, version.id, version_was_current, previous_ids
            )
            return "lease_lost"
        except (ParseError, PermanentIngestionError, PermanentEmbeddingError) as exc:
            outcome = await _finish_failure(
                factory, job.id, version.id, owner, exc, permanent=True, settings=settings
            )
            await _restore_flags(
                index, flags_switched, version.id, version_was_current, previous_ids
            )
            return "failed_permanent" if outcome != "lease_lost" else "lease_lost"
        except Exception as exc:
            logger.exception(
                "ingestion stage failed",
                extra={"job_id": str(job.id), "stage": job.stage},
            )
            outcome = await _finish_failure(
                factory, job.id, version.id, owner, exc, permanent=False, settings=settings
            )
            await _restore_flags(
                index, flags_switched, version.id, version_was_current, previous_ids
            )
            if outcome == "failed":
                logger.exception("ingestion job failed permanently", extra={"job_id": str(job.id)})
            return outcome
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        if embedder is not None:
            embedder.close()
        index.close()
        await engine.dispose()


async def _restore_flags(
    index: IndexClient,
    flags_switched: bool,
    version_id: uuid.UUID,
    version_was_current: bool,
    previous_ids: list[uuid.UUID],
) -> None:
    """If the Qdrant switch happened but the relational state did not, put the old flags back."""
    if not flags_switched:
        return
    try:
        await asyncio.to_thread(index.set_version_current, version_id, version_was_current)
        for previous in previous_ids:
            await asyncio.to_thread(index.set_version_current, previous, True)
    except Exception:
        logger.exception(
            "failed to restore Qdrant current-version flags", extra={"version_id": str(version_id)}
        )


async def dispatch_pending_jobs(*, settings: Settings | None = None, limit: int = 100) -> int:
    """Send eligible jobs to Celery: queued jobs whose retry time has come, and running jobs whose
    lease expired after a crash. Jobs that have used all their attempts are included so that the
    claim step closes them as failed."""
    settings = settings or get_settings()
    now = datetime.now(UTC)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(IngestionJob)
                    .where(
                        (
                            (IngestionJob.status == JobStatus.QUEUED.value)
                            & (
                                IngestionJob.next_retry_at.is_(None)
                                | (IngestionJob.next_retry_at <= now)
                            )
                        )
                        | (
                            (IngestionJob.status == JobStatus.RUNNING.value)
                            & (IngestionJob.lease_expires_at < now)
                        )
                    )
                    .order_by(IngestionJob.created_at)
                    .limit(limit)
                )
            ).all()
            ids = [row.id for row in rows]
        if not ids:
            return 0
        from nexusai.workers.celery_app import celery_app

        for item_id in ids:
            celery_app.send_task(
                "nexusai.process_ingestion_job", args=[str(item_id)], task_id=str(item_id)
            )
        return len(ids)
    finally:
        await engine.dispose()
