"""Judge calibration (P7-03, ADR-0015): how often the LLM judge agrees with hand-assigned labels.

`eval/datasets/judge_calibration_v1.jsonl` holds 30 answers to golden questions, each built to
have a known verdict: correct paraphrases, answers missing an asked-for fact, answers with a wrong
number, answers faithful to a superseded document, correct answers citing the wrong section, and
correct answers with one invented statement. The judge grades each one blind; the report gives
agreement and Cohen's kappa per axis, and the confusion matrices.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from nexusai.evaluation.judge import (
    CORRECTNESS_SCORE,
    FAITHFULNESS_SCORE,
    CorrectnessVerdict,
    FaithfulnessVerdict,
    LlmJudge,
)

FAITHFULNESS_LABELS: tuple[str, ...] = tuple(FAITHFULNESS_SCORE)
CORRECTNESS_LABELS: tuple[str, ...] = tuple(CORRECTNESS_SCORE)


class CalibrationSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str
    source_item: str
    question: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    evidence: list[str]
    answer: str = Field(min_length=1)
    label_faithfulness: FaithfulnessVerdict
    label_correctness: CorrectnessVerdict
    note: str


def load_calibration(path: Path) -> list[CalibrationSample]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [CalibrationSample.model_validate(json.loads(line)) for line in lines]


@dataclass(frozen=True)
class Judged:
    sample: CalibrationSample
    faithfulness: str | None  # None: the judge failed on this sample
    correctness: str | None


def _label(score: float | None, table: dict[str, float]) -> str | None:
    if score is None:
        return None
    return next(name for name, value in table.items() if value == score)


def run_calibration(samples: Sequence[CalibrationSample], judge: LlmJudge) -> list[Judged]:
    judged = []
    for sample in samples:
        grade = judge.grade(
            question=sample.question,
            reference=sample.reference,
            evidence=sample.evidence,
            answer=sample.answer,
        )
        judged.append(
            Judged(
                sample,
                _label(grade.faithfulness, FAITHFULNESS_SCORE),
                _label(grade.correctness, CORRECTNESS_SCORE),
            )
        )
    return judged


@dataclass(frozen=True)
class AxisAgreement:
    n: int  # samples the judge graded (failures excluded)
    failures: int
    exact: float  # share of graded samples with the same label
    binary: float  # same pass/fail (top label vs the rest)
    kappa: float  # Cohen's kappa on the three labels
    confusion: dict[tuple[str, str], int]  # (human, judge) -> count


def agreement(pairs: Sequence[tuple[str, str | None]], labels: Sequence[str]) -> AxisAgreement:
    graded = [(h, j) for h, j in pairs if j is not None]
    failures = len(pairs) - len(graded)
    n = len(graded)
    if n == 0:
        return AxisAgreement(0, failures, 0.0, 0.0, 0.0, {})
    exact = sum(h == j for h, j in graded) / n
    top = labels[0]
    binary = sum((h == top) == (j == top) for h, j in graded) / n
    human, judge = Counter(h for h, _ in graded), Counter(j for _, j in graded)
    expected = sum(human[label] * judge[label] for label in labels) / (n * n)
    kappa = 1.0 if expected == 1.0 else (exact - expected) / (1.0 - expected)
    confusion = Counter(graded)
    return AxisAgreement(n, failures, exact, binary, kappa, dict(confusion))


def summarise(judged: Sequence[Judged]) -> dict[str, AxisAgreement]:
    return {
        "faithfulness": agreement(
            [(j.sample.label_faithfulness, j.faithfulness) for j in judged], FAITHFULNESS_LABELS
        ),
        "correctness": agreement(
            [(j.sample.label_correctness, j.correctness) for j in judged], CORRECTNESS_LABELS
        ),
    }


Axis = Literal["faithfulness", "correctness"]


def render(judged: Sequence[Judged], *, judge_model: str, prompt_hash: str, file: str) -> str:
    result = summarise(judged)
    lines = [
        "# Judge calibration",
        "",
        f"Judge `{judge_model}`, prompt `answer_judge/v1` (`{prompt_hash[:12]}`), "
        f"{len(judged)} hand-labelled samples from `{file}`.",
        "",
        "| Axis | Graded | Judge failures | Exact agreement | Pass/fail agreement | Kappa |",
        "|---|---|---|---|---|---|",
    ]
    for axis, a in result.items():
        lines.append(
            f"| {axis} | {a.n} | {a.failures} | {a.exact:.2f} | {a.binary:.2f} | {a.kappa:.2f} |"
        )
    for axis, labels in (
        ("faithfulness", FAITHFULNESS_LABELS),
        ("correctness", CORRECTNESS_LABELS),
    ):
        confusion = result[axis].confusion
        lines += ["", f"## {axis}: human label (rows) vs judge (columns)", ""]
        lines.append("| | " + " | ".join(labels) + " |")
        lines.append("|---" * (len(labels) + 1) + "|")
        for human in labels:
            row = " | ".join(str(confusion.get((human, j), 0)) for j in labels)
            lines.append(f"| {human} | {row} |")
    disagreements = [
        j
        for j in judged
        if j.faithfulness != j.sample.label_faithfulness
        or j.correctness != j.sample.label_correctness
    ]
    lines += ["", "## Disagreements", ""]
    if disagreements:
        lines += ["| Sample | Kind | Human | Judge | Note |", "|---|---|---|---|---|"]
        for j in disagreements:
            s = j.sample
            human = f"{s.label_faithfulness} / {s.label_correctness}"
            model = f"{j.faithfulness or 'failed'} / {j.correctness or 'failed'}"
            lines.append(f"| {s.id} | {s.kind} | {human} | {model} | {s.note} |")
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"
