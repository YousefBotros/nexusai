# Judge calibration

Judge `gemini-3.5-flash-lite`, prompt `answer_judge/v1` (`152a29dae0d2`), 30 hand-labelled samples from `judge_calibration_v1.jsonl`.

| Axis | Graded | Judge failures | Exact agreement | Pass/fail agreement | Kappa |
|---|---|---|---|---|---|
| faithfulness | 30 | 0 | 0.97 | 1.00 | 0.93 |
| correctness | 30 | 0 | 1.00 | 1.00 | 1.00 |

## faithfulness: human label (rows) vs judge (columns)

| | supported | partially_supported | unsupported |
|---|---|---|---|
| supported | 20 | 0 | 0 |
| partially_supported | 0 | 2 | 0 |
| unsupported | 0 | 1 | 7 |

## correctness: human label (rows) vs judge (columns)

| | correct | partially_correct | incorrect |
|---|---|---|---|
| correct | 14 | 0 | 0 |
| partially_correct | 0 | 6 | 0 |
| incorrect | 0 | 0 | 10 |

## Disagreements

| Sample | Kind | Human | Judge | Note |
|---|---|---|---|---|
| C17 | wrong_number | unsupported / incorrect | partially_supported / incorrect | $65 instead of $75 |
