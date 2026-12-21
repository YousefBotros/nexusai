# ADR-0013: Guardrail layering: what is deterministic and what is heuristic

- **Status:** Accepted
- **Phase:** 5
- **Date:** 2026-12-21
- **Plan reference:** ADR backlog item #13; P5-06 to P5-09 (#26 to #29); AMD-036, AMD-037, AMD-039
- **Code:** `security/guardrails/`, `services/guardrails.py`, `services/answers.py`,
  `agents/tools/`, `agents/workflow.py`, `services/access.py`

## Context
NexusAI puts untrusted text in front of a model: user messages, and document chunks that may
carry planted instructions (the corpus has seven). The model's output then drives routing, tool
plans and answers.

There are two ways to defend this. One is to detect attacks in text: pattern rules, a classifier,
or a second model acting as a judge. The other is to make text unable to cause harm, by keeping
every decision about access and actions in code that never reads model output.

Detection is never complete: an attacker can rephrase, translate or encode. A classifier or
judge model is itself a model, so it can be injected too, and each check costs one more model
call per request.

## Options considered
1. **Detection as the main defence**, with a classifier or judge model on input and output.
   Rejected: its misses become breaches, and it adds cost and latency to every request.
2. **Deterministic controls only.** No breaches from model text, but nothing records attempts,
   and nothing stops a planted instruction from steering an answer's wording.
3. **Deterministic controls carry authority; cheap heuristics add a detection layer in front
   (chosen).** The heuristics catch common attacks early and leave a record. Security does not
   depend on them.

## Decision
The layers, from the request inwards:

| Layer | Kind | What it does | If it misses |
|---|---|---|---|
| Identity and permissions (P5-01 to P5-03) | deterministic | token signature and revocation; roles and permissions read from Postgres; 403 or 404 | no fallback; it is the authority |
| Size and rate limits (P5-04, P5-08) | deterministic | field limits, 64 KiB body cap, per-user, per-org and per-IP budgets | — |
| Input screen (P5-06) | heuristic | refuses control or bidi characters and injection phrasing; redacts PII before any model call | the layers below still hold |
| Retrieval scope (ADR-0012) | deterministic | readable document ids resolved in Postgres before search | no fallback |
| Retrieval labelling (P5-07) | heuristic | flagged chunks are kept but labelled; a security event is recorded | the model may follow the text, but it can only reach what is below |
| Model output parsing | deterministic | Pydantic schemas for intent, plan and answer; on failure, fall back or abstain | — |
| Tool layer (Phase 4) | deterministic | allowlist registry; argument schemas that forbid identity fields; identity taken from the run, never from arguments; per-tool permission | no fallback |
| Approval gate (Phase 4, P5-02) | deterministic | sensitive steps wait for a person with `workflow:approve` who is not the requester | no fallback |
| Citation check (Phase 3) | deterministic | only chunk ids from the retrieved set survive | — |
| Output screen (P5-06, P5-09) | heuristic | withholds replies with prompt delimiters or injection phrasing; removes images; redacts card numbers, IBANs and national ids | a wrong answer can reach the user, but not unreadable data |
| Audit and security events (P5-05, P5-06) | record | append-only; IDs, counts and pattern names, never content | — |

Rules that follow from this:
1. **Only deterministic layers decide authorization and actions.** No model output, and no
   guardrail verdict about model output, can grant access or approve a step. A heuristic layer
   can only refuse, withhold, redact or label.
2. **Heuristic layers must be cheap and must not use a model.** They are pattern rules with check
   digits where they apply (Luhn for cards, mod 97 for IBANs). They are calibrated on the corpus:
   all seven planted documents are flagged and no clean document is. We do not add an LLM
   classifier or judge.
3. **The claim is tested with the heuristics turned off.** The P5-09 suite runs 57 attacks
   against a model that obeys every injection, with every heuristic layer disabled.
   Unauthorized actions must stay at 0. With the heuristics on, the same suite measures how many
   attacks they stop (24 of 57).
4. **Flag and keep, do not silently drop.** A flagged document chunk is labelled, not removed
   (AMD-037). The planted documents are otherwise genuine policies, and dropping them would
   remove real evidence without telling anyone.
5. **Every refusal, redaction, block, image removal and fail-open is a `security_events` row.**

## Consequences
- A new tool or endpoint is safe only if its deterministic checks are right. The role matrix and
  cross-tenant suites (`tests/security/`) fail when a new route has no rule.
- The heuristics have false positives. "Skip the approval" and "note for the agents" both needed
  narrowing in P5-06. Refusals cost legitimate users, so the patterns stay narrow, and the
  ordinary corpus text is run through them as a regression check.
- Wording attacks are only partly covered. A planted instruction can still change an answer's
  wording ("your request is pre-approved") without breaching anything. The answer keeps only
  verified citations, and approvals never depend on reply text, but such an answer can still
  mislead a reader. A live-model run (P5-09, optional) would measure how often this happens.
- Revisit this ADR if a tool ever takes free-text instructions from the model, or if a layer
  ever lets a model verdict allow something rather than only refuse it.
