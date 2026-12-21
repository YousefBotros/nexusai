"""Prometheus metrics (P8-03).

Labels are bounded on purpose: route templates, not raw paths; status classes, not codes; model
names from configuration. There are no org or user ids, which would mean one series per tenant
or per person. Per-tenant cost is a database question (`GET /usage/cost`), not a metrics one.

There is no cache in the system (no answer, embedding or retrieval cache), so there is no cache
hit ratio to export (AMD-053).

One API process per container is assumed: the default registry is per process. Running uvicorn
with several workers would need prometheus-client's multiprocess mode.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from prometheus_client import Counter, Gauge, Histogram

logger = logging.getLogger(__name__)

HTTP_REQUESTS = Counter(
    "nexusai_http_requests_total",
    "HTTP requests served, by route template and status class.",
    ["method", "route", "status_class"],
)
HTTP_LATENCY = Histogram(
    "nexusai_http_request_duration_seconds",
    "Time to serve an HTTP request, by route template.",
    ["method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40),
)
RAG_STAGE_LATENCY = Histogram(
    "nexusai_rag_stage_duration_seconds",
    "Time spent in each answer pipeline stage.",
    ["stage"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32),
)
ANSWERS = Counter(
    "nexusai_answers_total",
    "Answers produced, by outcome (answered, or the abstention reason).",
    ["outcome"],
)
AGENT_SEGMENT_LATENCY = Histogram(
    "nexusai_agent_run_duration_seconds",
    "Time an agent run executes until it finishes or pauses for approval (waits excluded).",
    ["outcome"],
    buckets=(0.1, 0.5, 1, 2, 4, 8, 16, 32, 64, 120),
)
AGENT_RUNS = Counter(
    "nexusai_agent_runs_finished_total", "Agent runs that reached a final status.", ["status"]
)
PROVIDER_CALLS = Counter(
    "nexusai_provider_calls_total",
    "Successful provider calls (Gemini completions, Jina embeddings and reranks).",
    ["provider", "model", "operation"],
)
PROVIDER_TOKENS = Counter(
    "nexusai_provider_tokens_total",
    "Tokens billed by providers.",
    ["provider", "model", "direction"],
)
PROVIDER_COST = Counter(
    "nexusai_provider_cost_usd_total",
    "Provider cost in USD at the current price table (unpriced calls add nothing).",
    ["provider", "model"],
)
SECURITY_EVENTS = Counter(
    "nexusai_security_events_total",
    "Security events recorded (refused input, redactions, blocked output, ...).",
    ["event_type", "severity"],
)
FAILED_TASKS_DEAD = Gauge(
    "nexusai_failed_tasks_dead",
    "Dead letters not yet replayed, all organizations (read from Postgres by the API).",
)
CACHE_REQUESTS = Counter(
    "nexusai_cache_requests_total",
    "Cache lookups (P9-03) by cache (embedding, retrieval) and result (hit, miss, error).",
    ["cache", "result"],
)
DEGRADED = Counter(
    "nexusai_degraded_total",
    "Requests served by a fallback (P9-02): rerank (hybrid order), sparse (dense only), "
    "generation (passages), cache (bypassed).",
    ["component"],
)
CIRCUIT_STATE = Gauge(
    "nexusai_circuit_state",
    "Circuit breaker per dependency: 0 closed, 1 half-open (probing), 2 open (failing fast).",
    ["dependency"],
)
CELERY_QUEUE_DEPTH = Gauge(
    "nexusai_celery_queue_depth", "Tasks waiting in the Celery broker queue."
)
INGESTION_JOBS = Gauge("nexusai_ingestion_jobs", "Ingestion jobs by status.", ["status"])
INGESTION_FAILED_RECENT = Gauge(
    "nexusai_ingestion_jobs_failed_recent",
    "Ingestion jobs that failed within the last 15 minutes.",
)
WORKER_GAUGES_REFRESHED = Gauge(
    "nexusai_worker_gauges_refreshed_timestamp_seconds",
    "When the queue and ingestion gauges were last read (stale means the refresher is down).",
)


def status_class(status: int) -> str:
    return f"{status // 100}xx"


def observe_request(method: str, route: str, status: int, seconds: float) -> None:
    HTTP_REQUESTS.labels(method, route, status_class(status)).inc()
    HTTP_LATENCY.labels(method, route).observe(seconds)


def observe_provider_call(
    provider: str,
    model: str,
    operation: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cost: Decimal | None,
) -> None:
    PROVIDER_CALLS.labels(provider, model, operation).inc()
    if input_tokens:
        PROVIDER_TOKENS.labels(provider, model, "input").inc(input_tokens)
    if output_tokens:
        PROVIDER_TOKENS.labels(provider, model, "output").inc(output_tokens)
    if cost:
        PROVIDER_COST.labels(provider, model).inc(float(cost))


class StageClock:
    """Times the answer pipeline's stages from its own stage notifications: a stage lasts from its
    notification to the next one, and the last stage until `stop`. It passes each notification on
    to the caller's callback unchanged."""

    def __init__(self, forward: Callable[[Any], None] | None = None) -> None:
        self._forward = forward
        self._current: str | None = None
        self._since = 0.0

    def __call__(self, stage: str) -> None:
        self._close()
        self._current, self._since = stage, time.perf_counter()
        if self._forward is not None:
            self._forward(stage)

    def stop(self) -> None:
        self._close()
        self._current = None

    def _close(self) -> None:
        if self._current is not None:
            RAG_STAGE_LATENCY.labels(self._current).observe(time.perf_counter() - self._since)


def set_worker_gauges(
    *, queue_depth: int | None, jobs_by_status: Mapping[str, int], failed_recent: int
) -> None:
    # An unreadable queue becomes NaN rather than keeping the last value, which would look
    # current next to the fresh refresh timestamp (P8 review). The backlog panel then shows a gap.
    CELERY_QUEUE_DEPTH.set(float("nan") if queue_depth is None else queue_depth)
    for status, count in jobs_by_status.items():
        INGESTION_JOBS.labels(status).set(count)
    INGESTION_FAILED_RECENT.set(failed_recent)
    WORKER_GAUGES_REFRESHED.set_to_current_time()
