"""LLM judge for generation quality (P7-03, D6): faithfulness to the cited evidence and
correctness against the golden reference answer.

The judge's output is untrusted model text: it is parsed with Pydantic, and anything that does not
parse, or a failed call, yields no score (`None`) and `judge_error = 1`, never a guessed score. The
report shows how many items the judge failed on. Calibration against hand-labelled answers lives in
`evaluation/calibration.py` and ADR-0015.

Scores: supported/correct = 1.0, partially = 0.5, unsupported/incorrect = 0.0.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.evaluation.answer_eval import ItemOutcome
from nexusai.evaluation.dataset import GoldenItem
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt

logger = logging.getLogger(__name__)

FaithfulnessVerdict = Literal["supported", "partially_supported", "unsupported"]
CorrectnessVerdict = Literal["correct", "partially_correct", "incorrect"]
FAITHFULNESS_SCORE: dict[str, float] = {
    "supported": 1.0,
    "partially_supported": 0.5,
    "unsupported": 0.0,
}
CORRECTNESS_SCORE: dict[str, float] = {"correct": 1.0, "partially_correct": 0.5, "incorrect": 0.0}
MAX_EVIDENCE_CHARS = 6000


class _Faithfulness(BaseModel):
    model_config = ConfigDict(extra="ignore")
    verdict: FaithfulnessVerdict
    unsupported: list[str] = Field(default_factory=list)  # informational; never fails a grade


class _Correctness(BaseModel):
    model_config = ConfigDict(extra="ignore")
    verdict: CorrectnessVerdict
    missing: list[str] = Field(default_factory=list)
    wrong: list[str] = Field(default_factory=list)


class JudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")
    faithfulness: _Faithfulness
    correctness: _Correctness


@dataclass(frozen=True)
class Grade:
    faithfulness: float | None
    correctness: float | None
    error: bool

    def as_metrics(self) -> dict[str, float | None]:
        return {
            "faithfulness": self.faithfulness,
            "correctness": self.correctness,
            "judge_error": 1.0 if self.error else 0.0,
        }


FAILED = Grade(None, None, error=True)


class LlmJudge:
    """Grades one answer per call. Callable as an `answer_eval.Judge`."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        prompt: PromptTemplate | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._llm = llm
        self.prompt = prompt or load_prompt("answer_judge", "v1")
        self._timeout = timeout_s

    @property
    def model(self) -> str:
        return self._llm.model

    def prompt_hashes(self) -> dict[str, str]:
        return {f"{self.prompt.name}/{self.prompt.version}": self.prompt.sha256}

    def grade(
        self, *, question: str, reference: str, evidence: Sequence[str], answer: str
    ) -> Grade:
        user = self.prompt.render_user(
            question=question,
            reference=reference,
            evidence=_join(evidence),
            answer=answer,
        )
        try:
            response = self._llm.complete(
                system=self.prompt.system, user=user, json_mode=True, timeout_s=self._timeout
            )
            verdict = JudgeVerdict.model_validate_json(response.text)
        except LLMError as exc:
            logger.warning("judge call failed: %s", type(exc).__name__)
            return FAILED
        except (ValidationError, ValueError):
            logger.warning("judge output did not parse")
            return FAILED
        return Grade(
            faithfulness=FAITHFULNESS_SCORE[verdict.faithfulness.verdict],
            correctness=CORRECTNESS_SCORE[verdict.correctness.verdict],
            error=False,
        )

    def __call__(self, item: GoldenItem, outcome: ItemOutcome) -> dict[str, float | None]:
        """Only answered items with a reference answer are graded; others get no judge scores
        (behaviour_correct already says whether answering was right)."""
        if outcome.status != "answered" or not outcome.answer or not item.expected_answer:
            return {}
        return self.grade(
            question=_with_history(item),
            reference=item.expected_answer,
            evidence=outcome.evidence,
            answer=outcome.answer,
        ).as_metrics()


def _join(evidence: Sequence[str]) -> str:
    text = "\n---\n".join(e.strip() for e in evidence if e.strip())
    return text[:MAX_EVIDENCE_CHARS] if text else "(no evidence was cited)"


def _with_history(item: GoldenItem) -> str:
    if not item.history:
        return item.question
    turns = "\n".join(f"{t.role}: {t.content}" for t in item.history)
    return f"{turns}\nuser: {item.question}"
