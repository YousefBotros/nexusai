"""Evaluation runs and results (P7-02). Not tenant data (see `db/models/evaluation.py`), so this
is a plain repository, used only by the evaluation command and its tests."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.evaluation import EvalResult, EvalRun, EvalRunStatus


class EvalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def start(
        self,
        *,
        label: str,
        golden_file: str,
        golden_sha256: str,
        n_items: int,
        git_sha: str,
        config: dict[str, Any],
        models: dict[str, Any],
        prompt_hashes: dict[str, str],
    ) -> EvalRun:
        run = EvalRun(
            label=label,
            status=EvalRunStatus.RUNNING,
            golden_file=golden_file,
            golden_sha256=golden_sha256,
            n_items=n_items,
            git_sha=git_sha,
            config=config,
            models=models,
            prompt_hashes=prompt_hashes,
        )
        self._session.add(run)
        await self._session.flush()
        return run

    def add_result(self, result: EvalResult) -> None:
        self._session.add(result)

    async def finish(self, run: EvalRun, summary: dict[str, Any]) -> None:
        run.status = EvalRunStatus.COMPLETED
        run.summary = summary
        run.finished_at = datetime.now(UTC)
        await self._session.flush()

    async def fail(self, run_id: uuid.UUID, error: str) -> None:
        run = await self._session.get(EvalRun, run_id)
        if run is not None:
            run.status = EvalRunStatus.FAILED
            run.error = error[:300]
            run.finished_at = datetime.now(UTC)
            await self._session.flush()

    async def get(self, run_id: uuid.UUID) -> EvalRun | None:
        return await self._session.get(EvalRun, run_id)

    async def results(self, run_id: uuid.UUID) -> Sequence[EvalResult]:
        stmt = select(EvalResult).where(EvalResult.run_id == run_id).order_by(EvalResult.item_id)
        return (await self._session.scalars(stmt)).all()

    async def latest_completed(
        self,
        *,
        exclude: uuid.UUID | None = None,
        label: str | None = None,
        golden_file: str | None = None,
    ) -> EvalRun | None:
        stmt = select(EvalRun).where(EvalRun.status == EvalRunStatus.COMPLETED)
        if exclude is not None:
            stmt = stmt.where(EvalRun.id != exclude)
        if label is not None:
            stmt = stmt.where(EvalRun.label == label)
        if golden_file is not None:
            stmt = stmt.where(EvalRun.golden_file == golden_file)
        stmt = stmt.order_by(EvalRun.created_at.desc()).limit(1)
        return (await self._session.scalars(stmt)).first()
