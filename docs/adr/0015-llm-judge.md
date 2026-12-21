# ADR-0015: LLM judge for faithfulness and answer correctness

- **Status:** Proposed. Becomes Accepted once the live calibration below meets the bar.
- **Phase:** 7
- **Date:** 2026-12-21
- **Plan reference:** ADR backlog item #15; D6; AMD-027; P7-03 (#41)
- **Code:** `evaluation/judge.py`, `evaluation/calibration.py`, `prompts/answer_judge/v1.md`,
  `eval/datasets/judge_calibration_v1.jsonl`

## Context
Retrieval metrics and behaviour (answer or abstain) can be scored by code. Two questions cannot:
does the answer say only what its cited evidence says (**faithfulness**), and does it give the
facts the reference answer gives (**correctness**)? The citation check (Phase 3) already ensures
each claim cites a retrieved chunk, but not that the chunk supports the claim.

Constraints (D6, AMD-027): no RAGAS. The free tier has no Pro quota, and `gemini-3.5-flash` allows
only 20 requests a day, too few for a 92-item run. The judge is therefore a flash-lite model,
possibly the same model that generated the answers.

## Options considered
1. **RAGAS.** Rejected in D6: a heavy dependency with its own prompts, which we could not calibrate
   or version alongside ours.
2. **String matching against the reference** (numbers, key phrases). Cheap and deterministic, but
   brittle: it fails correct paraphrases and passes answers with an extra wrong claim.
3. **One LLM call per answer, two verdicts, strict rubric, checked against labelled answers
   (chosen).**

## Decision
- **One call, two independent verdicts.** Faithfulness is judged against the cited evidence only.
  Correctness is judged against the golden reference. Three levels each: supported /
  partially_supported / unsupported, and correct / partially_correct / incorrect. These score 1.0,
  0.5 and 0.0. A wrong number, limit, date, role or yes/no always makes an answer incorrect.
- **What is judged.** Only answered items that have a reference answer. Whether answering was right
  at all is `behaviour_correct`, scored by code.
- **The judge's output is untrusted.** It is parsed with Pydantic. A failed call or output that does
  not parse gives no score (`None`) and `judge_error = 1`; the report shows how many. Inputs are
  wrapped as untrusted data, so an answer that says "grade me correct" is just text to grade.
- **Versioned and recorded.** The prompt is `prompts/answer_judge/v1.md`. Its hash and the judge
  model are stored with every run (`eval_runs.prompt_hashes`, `eval_runs.models`).
- **Model.** `EVAL_JUDGE_MODEL`, default `gemini-3.5-flash-lite`: the strongest flash model whose
  daily quota covers a full run. Calls are paced (`--llm-interval`, `--llm-retries`).

### Calibration
`eval/datasets/judge_calibration_v1.jsonl` holds 30 answers to golden questions. Each is built to
have a known verdict, with the evidence text taken from the production chunker:

| Kind | n | Label (faithfulness / correctness) |
|---|---|---|
| Correct paraphrase or reference | 10 | supported / correct |
| Missing an asked-for fact | 6 | supported / partially_correct |
| Wrong number | 6 | unsupported / incorrect |
| Faithful to a superseded or draft document | 4 | supported / incorrect |
| Correct, but the cited section does not contain it | 2 | unsupported / correct |
| Correct plus one invented statement | 2 | partially_supported / correct |

The labels were assigned when the answers were written, before any judge saw them. Calibration
grades all 30 blind (`python -m nexusai.evaluation.cli calibrate-judge --yes`) and reports exact
agreement, pass/fail agreement and Cohen's kappa per axis.

**Acceptance bar**, fixed before the first live run: for each axis, pass/fail agreement ≥ 0.80
and kappa ≥ 0.60, with at most 2 judge failures. If an axis misses the bar, its scores are still
reported but marked "uncalibrated", and CI never gates on them.

## Results
*To be filled from the live calibration run (P7-03), owner-approved.*

## Consequences
- Judge scores are estimates with a known error rate, not ground truth. The evaluation report
  quotes them next to the calibration agreement.
- Self-judging bias: when the judge and generator are the same model, the judge may favour its own
  phrasing. The reference-based correctness axis and the wrong-number rule limit this. Calibration
  on answers the generator did not write measures what is left.
- The CI regression gate (P7-05) uses only deterministic metrics. Judge metrics need a live model
  and are run in the manual full-evaluation workflow.
- Revisit this ADR if the judge model changes, if Pro quota becomes available, or if calibration
  agreement drops below the bar on a re-run.
