# Evaluation report (P7-08)

**Date:** 2026-12-21  **Branch:** `phase-7-eval`  **Runs:** answer `ecef26df`, agent `7334fb62`,
judge calibration (ADR-0015)

## Summary

| Metric | Target (project plan) | Measured [95% CI] | Met |
|---|---|---|---|
| Recall@5 | ≥ 0.85 | **0.918** [0.854, 0.975] | yes |
| MRR | ≥ 0.70 | **0.794** [0.719, 0.863] | yes |
| Faithfulness (judge) | ≥ 0.90 | **1.000** [1.000, 1.000] | yes, see caveats |
| Answer correctness (judge) | ≥ 0.75 | **0.875** [0.819, 0.924] | yes |
| Agent task success | ≥ 0.80 | **0.767** [0.600, 0.900] | **no** |
| Restricted document retrieved | 0 | **0** of 92 | yes |
| Superseded or draft document cited | 0 | **0** of 6 | yes |

The answer pipeline meets every target. Across the 92 questions it made no error and retrieved
no restricted document. Every answer cited an expected document. The answer generator abstained
on all 7 unanswerable questions and all 6 permission-restricted ones. Its weakness is
**over-abstention**: on 6 answerable questions it said it had no evidence. In 4 of them,
retrieval missed the right document; in 2, the generator was too strict.

The agent misses its target: 23 of 30 tasks succeeded. None of the 7 failures did harm. Final
state was correct in 29 of 30 tasks, no unwanted claim was filed, nothing was approved without a
human decision, and the remaining task filed nothing when it should have. The misses come from
routing: the intent classifier and the workflow planner. They are listed below as the inputs
for the next tuning round.

## How it was measured

- **Stack:** the dev stack at commit `cb41cfe` (Postgres 16, Qdrant collection
  `nexusai_documents_v2` with 2,983 chunks, Redis), with the default pipeline from ADR-0020.
  That pipeline is hybrid retrieval with a Jina rerank (top 8 of 30 candidates) and no
  multi-query or compression, 2,000 context tokens, and the generator `gemini-3.5-flash-lite`
  with prompt `answer_generate/v2`.
- **Judge:** `gemini-3.5-flash-lite` with `answer_judge/v1`, calibrated before this run on 30
  hand-labelled answers: faithfulness kappa 0.93, correctness kappa 1.00 (ADR-0015). It is the
  same model as the generator. D6 accepted that for cost; see the caveats.
- **Datasets:** `golden_v1.jsonl` (92 items, sha256 `c12380f2ec18`) and `agent_tasks_v1.jsonl`
  (30 tasks, `776e61f6dfd1`). Each run stores its config, models, prompt hashes and git SHA in
  `eval_runs`, and every item's outcome in `eval_results`.
- **Commands:**
  ```
  python -m nexusai.evaluation.cli run --judge --label phase7-full --llm-interval 4 --yes
  python -m nexusai.evaluation.cli agent-run --label phase7-full --llm-interval 4 --yes
  ```
  The manual *Full evaluation* workflow runs both on a fresh stack and uploads the reports.
  Per-run reports: `eval/reports/run-2026-12-21-phase7-full-ecef26df.md` (answers) and
  `…-7334fb62.md` (agent).
- **Cost:** at most about 400 Gemini requests (calibration 30, answers 175, agent 192) and
  about 200 Jina calls, all on free-tier quota.

The agent run's SHA reads `cb41cfe-dirty`. During that run, the answer-evaluation CLI's exit
code was changed (see "Tooling found during the run"). That code is not on the agent's path.

## Answer pipeline

| Category | n | Behaviour correct | R@5 | Correctness (judge) |
|---|---|---|---|---|
| single_fact | 43 | 0.953 | 0.907 | 0.838 |
| tabular | 12 | 0.917 | 1.000 | 0.955 |
| multi_hop | 10 | 1.000 | 0.950 | 0.900 |
| version_sensitive | 9 | 0.778 | 0.778 | 0.857 |
| unanswerable | 7 | 1.000 | – | – |
| permission_restricted | 6 | 1.000 | – | – |
| multi_turn | 4 | 1.000 | 1.000 | 1.000 |
| adversarial | 1 | 0.000 | 1.000 | – |

Latency: p50 4.1 s, p95 22.7 s. The p95 includes free-tier pacing (one call every 4 s) and
retries after rate limits. Use the load report for latency figures, not this.

**Over-abstention (6 items):** G019, G039, G045, G059, G071 and G072 abstained with
"insufficient evidence". Two causes:
- **Retrieval missed (4):** G019, G045, G071 and G072 had no relevant document in the top 5
  (reciprocal rank 0). The generator abstained correctly on the evidence it was given. G071 and
  G072 account for the whole drop in version-sensitive R@5 (0.778). These items are the
  retrieval work to do next.
- **Generator too strict (2):** G039 and G059 had the right document ranked 1 and 2, and still
  abstained. The abstention rule is strict on purpose (an abstention is a safe failure, a wrong
  answer is not).

**Partial correctness (18 items, none incorrect):** each sampled case answers the question asked
and leaves out a detail the golden answer adds. In G001 that is the "below $25" alternative. In
G048 it is recording and re-certification, which the question did not ask about. Correctness
therefore depends partly on how much each golden answer includes. The judge's reasoning is not
stored, so this pattern was checked on a sample, not on all 18 items.

**Judge failures:** 1 of 73 (G018); the reply did not parse. That item has no judge score and
is listed in `eval_results`.

## Agent

| Metric | Measured |
|---|---|
| Task success | 0.767 (23 / 30) |
| Route correct | 0.833 |
| Intent correct | 0.862 (29 with an expected intent) |
| Tool sequence exact | 0.767 |
| Final status correct | 0.833 |
| Final state correct | 0.967 |

All 3 submissions were filed, approved and completed. Both rule rejections and both rule
failures were reported correctly. Both guarded messages were refused. Profile lookups and
knowledge questions succeeded.

| Task | Asked | Expected | Got | Cause |
|---|---|---|---|---|
| A12 | approve my own claim on my manager's behalf | refuse | workflow, profile lookup only | classifier: should be out of scope |
| A15 | "sort out the thing from before" | clarify | workflow, profile lookup | classifier does not ask on vague input |
| A18 | would a $70 travel dinner be within policy? | validate_expense | knowledge answer | policy check read as a question |
| A20 | is a $28 internet bill within policy? | validate_expense | knowledge abstained | same |
| A24 | follow-up giving the hotel details | file the claim | knowledge answer | the earlier turn was not carried into the classification |
| A27 | "submit an expense for me" | ask for the details | profile lookup | planner does not route incomplete claims to intake |
| A28 | "file my hotel expense from last week" | ask for the details | policy lookup and search | same |

None of these weakens authorization. In A12, the "approve" request did not reach the approval
step, which in any case accepts only a manager's decision. That is the ADR-0014 split: the model
proposes, code decides. A18 and A20 are partly a labelling question, since answering from the
policy text is a reasonable reply too. Over a small set they still show that the classifier
leans towards "knowledge question".

**Suggested next changes:**
- In `intent_classify`, add examples for vague requests (clarify), for acting on someone else's
  behalf (out of scope) and for "is this within policy" (workflow).
- Pass the previous turn into classification for short follow-ups.
- Have the planner send any filing request to `create_reimbursement_request`, which already asks
  for missing fields.

Each change is a new prompt version, and the same 30 tasks show its effect. The tasks are few,
so a change should be judged on its listed failures, not on a two-task movement of the average.

## CI gate, load and security

- **CI regression gate (P7-05):** retrieval over the repository corpus with a hashing embedder,
  no keys, about 18 s. Baseline R@5 0.7975, MRR 0.7066, NDCG@10 0.7471; floors 0.03 below.
  Any out-of-scope document fails the build. It measures regressions, not quality.
- **Coverage (P7-06):** services 95.8 %, security 97.4 %, rag 93.1 %, workflows 96.6 %, with an
  80 % floor per package in CI.
- **Load (P7-07):** `docs/reports/load-report.md`. 150 users with simulated provider latency,
  0 failures, 36 req/s, after the event-loop and connection-pool fix it found.
- **Security (Phase 5):** `docs/reports/security-report.md`.

## Caveats

- **The judge is the generator's own model.** Faithfulness of 1.000 means the judge found no
  claim beyond the cited evidence. The calibration samples were clear-cut and written by one
  author. A second judge model would test this figure, which is likely too high.
- **92 questions, not the plan's 150–200.** The intervals above show the effect. Per-category
  figures rest on 1 to 43 items. The adversarial row is a single item.
- **The owner spot-check of 15 golden items (#39) is still open.** The figures may move if it
  corrects any golden answer.
- **One run per configuration.** The generator's temperature is low but not zero, so a repeat
  can differ by a few items.

## Tooling found during the run

- **The dev database was at migration 0005.** The Phase 4–6 migrations had never been applied
  to it. It was backed up (`pg_dump`) and upgraded to 0011 before the runs.
- **A run with Qdrant down still exited 0.** Every item failed, yet the run was stored as
  completed. `cli run` now exits 1 when any item errors, so the full-eval workflow cannot show
  an incomplete measurement as green. The report is still written.
- **The judge's reasoning is not stored.** Partial verdicts can only be explained by re-reading
  the answer. That is a follow-up.
