"""Agent graph state (ADR-0010 decision 2).

Only plain JSON-friendly values, so the Postgres checkpointer (ADR-0011) can store every state
without custom serialization. `org_id`, `user_id` and `request_id` are written by the server before
the graph starts; no node ever sets them from model output or tool input.
"""

from typing import Any, Literal, TypedDict, get_args

RunStatus = Literal[
    "completed",
    "abstained",
    "clarification_needed",
    "refused",
    "rejected",
    "failed",
]
FINAL_STATUSES: frozenset[str] = frozenset(get_args(RunStatus))


class AgentState(TypedDict, total=False):
    # Identity: server-set, read-only for nodes. `run_id` is set only for persisted runs.
    run_id: str
    org_id: str
    user_id: str
    request_id: str | None
    # Input. `message` is the screened text (PII redacted) once guard_input has run.
    message: str
    input_blocked: bool
    history: list[dict[str, str]]
    # Standalone form of `message` after contextualize (equal to it without history).
    query: str
    rewritten: bool
    # Routing (validated by IntentClassifier).
    route: str
    intent: str | None
    confidence: float | None
    # Workflow (P4-05).
    plan: list[dict[str, Any]]
    next_step: int
    step_results: dict[str, dict[str, Any]]
    approvals: dict[str, str]
    # Reimbursement path (P6-05): mode, request id and the approval card. Ids and validated
    # values only; the request itself lives in Postgres.
    reimbursement: dict[str, Any]
    # Text of a receipt sent with the run (parsed by code at the API, untrusted data).
    receipt_text: str | None
    # Bookkeeping.
    steps_taken: int
    # Output.
    reply: str
    citations: list[dict[str, Any]]
    status: str
