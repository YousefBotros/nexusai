# ADR-0014: LLM proposes, code validates, human approves, API executes

- **Status:** Accepted
- **Phase:** 6
- **Date:** 2026-12-21
- **Plan reference:** ADR backlog item #14; P6-01 to P6-07 (#31 to #37); AMD-040 to AMD-044
- **Code:** `workflows/extraction.py`, `workflows/rules.py`, `workflows/reimbursement.py`,
  `workflows/intake.py`, `workflows/submission.py`, `agents/workflow.py`,
  `services/agent_runs.py`, `integrations/erp.py`, `api/v1/reimbursements.py`

## Context
Phase 6 turns a sentence ("one night at the Hilton, 180 USD, client visit") into a payment
request in another company's ERP. That system moves money and has no undo. The sentence, the
receipt and any document the agent reads are untrusted text, and the model that reads them can
be wrong or be steered (ADR-0013).

The question is how much the model may decide. It could fill the request and submit it, it could
also judge whether the request meets the policy, or it could only read the text.

## Options considered
1. **The model runs the workflow:** it calls tools with arguments it writes, including the
   submit call. Rejected. One injected or misread value reaches the ERP, and nothing outside the
   model checks it.
2. **The model proposes and judges, and a person approves.** Rejected. The approver sees a
   verdict the model wrote ("within policy"), and approvers tend to agree with what they are
   shown. A policy check that runs on a model is a guess.
3. **The model only proposes field values. Code validates them against the policy, a person
   approves, and code calls the API (chosen).** Each stage has one owner, and only the model's
   stage reads untrusted text.

## Decision
A reimbursement passes four stages. Each stage takes the output of the one before it as data,
never as an instruction.

| Stage | Owner | What it may do | What it may not do |
|---|---|---|---|
| Propose | the model | choose the reimbursement path; extract field values from the employee's own messages and the receipt | write tool arguments that are used; judge the policy; pick an approver; submit |
| Validate | code (`rules.evaluate`) | check category, limit, per diem, 45/60-day window, receipt threshold and total, currency, duplicates; pick the approval level from the policy tiers | ask a model anything |
| Approve | a person | approve or reject the stored request, at the level the rules set | approve their own request, or a level above their role |
| Execute | code (`submission.submit`) | send the stored request to the ERP with its fixed idempotency key; retry; park as `failed` | change the request; submit twice |

What makes each stage hold:

1. **The plan picks a path, not arguments.** When the planner chooses `create_reimbursement_request`
   or `validate_expense`, the run takes the reimbursement path and the planner's arguments are
   discarded (AMD-043). Those tool fields are optional hints, so a plan is never rejected for
   leaving them out.
2. **Extraction is grounded.** Values come from the employee's message, their last three messages
   in the conversation, and an attached receipt. An amount that does not appear in that text is
   dropped (`not_in_source`). Fields that are missing or below 0.7 confidence lead to a
   clarifying question, not a guess (AMD-041). Code parses the receipt. The model only reads its
   text, and the claim may not exceed the receipt total.
3. **The rules come from the policy document.** Each rule value in `policies/data/*.json` carries
   its source sentence, and a test checks that the sentence and the number appear in the .docx
   (AMD-042). Failed rules reject the draft. Warnings are shown to the approver, never decided
   by a model.
4. **The approver sees the stored request.** The approval card is built from the database row,
   not from model text. The level (manager, head of department, executive) comes from the policy
   tiers. `may_approve` maps each level to roles and departments, and a request outside the
   caller's reach is a 404. Approvals expire after `APPROVAL_TTL_HOURS`, and a Celery beat sweep
   settles them as rejected.
5. **Execution is idempotent, and every step is committed.** Each request gets an idempotency
   key when it is created. Each attempt is claimed by a compare-and-set on status and attempt
   count, and committed before the ERP call. A lost reply is retried with the same key, and the
   ERP returns the first record. After `ERP_MAX_ATTEMPTS`, or on a 4xx, the request is `failed`.
   `POST /reimbursements/{id}/resume` puts it back in the loop with the same key, so no path
   creates a second ERP record (P6-05, P6-07). If a worker dies mid-submission, a beat sweep
   picks up in-flight rows untouched for `ERP_STALLED_AFTER_MINUTES` and carries them on the
   same way.
6. **Every transition is audited.** The state machine (`workflows/reimbursement.py`) allows only
   listed transitions. Each one writes an audit row with `from`, `to`, `reason` and the actor.
   Approval requests and decisions write their own rows.

## Consequences
- **The model cannot cause a payment by itself.** No model output, whether intent, plan,
  extracted value or reply, reaches the ERP without passing the rules and a person.
  `test_text_in_the_claim_cannot_skip_the_approval` (P6-07) covers the direct attempt; the P5-09
  suite covers the tool layer around it.
- **Without a receipt, any claim above the threshold fails** ($25 at AcmeBank, $30 at TelcoCo),
  as the policies say. Chat alone can only file small claims. Employees attach the receipt
  through `POST /agent/runs/with-receipt` or the UI's Expenses page.
- **Approvers can still approve a bad claim.** The rules catch what the policy writes down. The
  rest, such as "is this really a client visit", is the approver's job, and the card shows the
  warnings to help with it.
- **"Notify" is an audit row and the run's reply.** No mail is sent yet. A real channel would
  hook in at `reimbursement.notified`.
- **An approved request can sit in `failed` until someone resumes it.** Resume is manual on
  purpose: a person should look at why the ERP refused it. An automatic retry sweep is easy to
  add if parked requests pile up.
- **Revisit this ADR** if the model is ever given a tool whose arguments are used as written, if
  a rule is moved into a prompt, or if any path to the ERP skips `submission.submit`.
