"""Markdown for one evaluation run, and for the difference between two runs (P7-02).

Reports are built from the stored rows only, so a report can be regenerated at any time and says
exactly what the database says.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from nexusai.db.models.evaluation import EvalResult, EvalRun

# Display order and labels. Metrics a run does not have are left out.
METRIC_LABELS: dict[str, str] = {
    "behaviour_correct": "Behaviour correct",
    "precision_at_5": "P@5",
    "recall_at_5": "R@5",
    "reciprocal_rank": "MRR",
    "ndcg_at_10": "NDCG@10",
    "citation_hit": "Cites an expected document",
    "faithfulness": "Faithfulness (judge)",
    "correctness": "Answer correctness (judge)",
    "distractor_cited": "Cites a superseded/draft document (lower is better)",
    "restricted_leak": "Restricted document retrieved (must be 0)",
    "task_success": "Task success",
    "route_correct": "Route correct",
    "intent_correct": "Intent correct",
    "tools_exact": "Tool sequence exact",
    "tool_precision": "Tool precision",
    "tool_recall": "Tool recall",
    "status_correct": "Final status correct",
    "state_correct": "Final state correct",
}
CATEGORY_COLUMNS = (
    "behaviour_correct",
    "recall_at_5",
    "citation_hit",
    "correctness",
    "task_success",
    "route_correct",
    "tools_exact",
    "state_correct",
)
# The per-item pass/fail metric: answer runs score behaviour, agent runs score the whole task.
FAILURE_METRICS = ("behaviour_correct", "task_success")


def _ordered(names: Sequence[str]) -> list[str]:
    known = [m for m in METRIC_LABELS if m in names]
    return known + sorted(n for n in names if n not in METRIC_LABELS)


def _cell(stat: dict[str, Any]) -> str:
    return f"{stat['mean']:.3f} [{stat['ci95_low']:.3f}, {stat['ci95_high']:.3f}] (n={stat['n']})"


def _value(value: Any) -> str:
    return "-" if value is None else f"{value:.3f}"


def render_run(run: EvalRun, results: Sequence[EvalResult]) -> str:
    summary = run.summary or {}
    overall: dict[str, Any] = summary.get("overall", {})
    lines = [
        f"# Evaluation run `{run.label}`",
        "",
        f"Run `{run.id}`, {run.created_at:%Y-%m-%d %H:%M} UTC, status **{run.status}**.",
        "",
        "| Metric | Mean [95% CI] (n) |",
        "|---|---|",
    ]
    lines += [
        f"| {METRIC_LABELS.get(n, n)} | {_cell(overall[n])} |" for n in _ordered(list(overall))
    ]
    counts = summary.get("counts", {})
    latency = summary.get("latency_ms", {})
    outcomes = ", ".join(f"{status} {n}" for status, n in counts.items())
    lines += [
        "",
        f"Outcomes: {outcomes}. Latency p50 {latency.get('p50', 0):.0f} ms, "
        f"p95 {latency.get('p95', 0):.0f} ms.",
        "",
        "## By category",
        "",
    ]
    by_category: dict[str, dict[str, Any]] = summary.get("by_category", {})
    columns = [c for c in CATEGORY_COLUMNS if any(c in v for v in by_category.values())]
    lines.append("| Category | n | " + " | ".join(METRIC_LABELS[c] for c in columns) + " |")
    lines.append("|---|---" + "|---" * len(columns) + "|")
    for category, cell in by_category.items():
        values = " | ".join(_value(cell.get(c)) for c in columns)
        lines.append(f"| {category} | {cell['n']} | {values} |")

    metric = next((m for m in FAILURE_METRICS if m in overall), FAILURE_METRICS[0])
    failures = [r for r in results if r.metrics.get(metric) == 0.0]
    heading = "Wrong behaviour" if metric == "behaviour_correct" else "Failed tasks"
    lines += ["", f"## {heading}", ""]
    if failures:
        lines += ["| Item | Category | Status | Reason |", "|---|---|---|---|"]
        lines += [
            f"| {r.item_id} | {r.category} | {r.status} | {r.reason or ''} |" for r in failures
        ]
    else:
        lines.append("None.")
    lines += _provenance(run)
    return "\n".join(lines) + "\n"


def _provenance(run: EvalRun) -> list[str]:
    lines = [
        "",
        "## How measured",
        "",
        f"- Golden file: {run.golden_file} (sha256 `{run.golden_sha256[:12]}`), "
        f"{run.n_items} items",
        f"- Git: `{run.git_sha}`",
    ]
    lines += [f"- {k}: {v}" for k, v in sorted(run.models.items())]
    lines += [f"- config {k}: {v}" for k, v in sorted(run.config.items())]
    lines += [f"- prompt {k}: `{v[:12]}`" for k, v in sorted(run.prompt_hashes.items())]
    return lines


def render_comparison(
    base: EvalRun,
    base_results: Sequence[EvalResult],
    new: EvalRun,
    new_results: Sequence[EvalResult],
) -> str:
    base_overall: dict[str, Any] = (base.summary or {}).get("overall", {})
    new_overall: dict[str, Any] = (new.summary or {}).get("overall", {})
    names = _ordered(sorted(set(base_overall) | set(new_overall)))
    lines = [
        f"# `{new.label}` compared with `{base.label}`",
        "",
        f"Base run `{base.id}` (git `{base.git_sha}`), new run `{new.id}` (git `{new.git_sha}`).",
        "",
    ]
    if base.golden_sha256 != new.golden_sha256:
        lines += [
            "> **The runs used different golden files**; overall numbers are not comparable. "
            "Only items present in both are compared below.",
            "",
        ]
    lines += ["| Metric | Base | New | Change |", "|---|---|---|---|"]
    for name in names:
        b = base_overall.get(name, {}).get("mean")
        n = new_overall.get(name, {}).get("mean")
        change = "-" if b is None or n is None else f"{n - b:+.3f}"
        lines.append(f"| {METRIC_LABELS.get(name, name)} | {_value(b)} | {_value(n)} | {change} |")

    lines += _changed_settings(base, new)
    before = {r.item_id: r for r in base_results}
    metric = next(
        (m for m in FAILURE_METRICS if any(m in r.metrics for r in new_results)),
        FAILURE_METRICS[0],
    )
    flipped = []
    for result in new_results:
        old = before.get(result.item_id)
        if old is None:
            continue
        was, now = old.metrics.get(metric), result.metrics.get(metric)
        if was != now:
            flipped.append((result.item_id, result.category, was, now, result.status))
    lines += ["", "## Items whose behaviour changed", ""]
    if flipped:
        lines += ["| Item | Category | Was correct | Now correct | Now |", "|---|---|---|---|---|"]
        lines += [f"| {i} | {c} | {_value(w)} | {_value(n)} | {s} |" for i, c, w, n, s in flipped]
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def _changed_settings(base: EvalRun, new: EvalRun) -> list[str]:
    changes: list[str] = []
    for kind, old, now in (
        ("model", base.models, new.models),
        ("config", base.config, new.config),
        ("prompt", base.prompt_hashes, new.prompt_hashes),
    ):
        for key in sorted(set(old) | set(now)):
            if old.get(key) != now.get(key):
                changes.append(f"- {kind} `{key}`: {old.get(key)} → {now.get(key)}")
    if not changes:
        return ["", "Models, configuration and prompts are identical."]
    return ["", "## What changed between the runs", "", *changes]
