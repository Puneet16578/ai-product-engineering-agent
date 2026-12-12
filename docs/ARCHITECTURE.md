# Architecture

The platform is a **case-management system with an AI driving each case**, not a chatbot with
tools. Every request becomes a durable Case that collects sourced facts, is classified, follows a
resolution path and closes only when the requester's original problem is verified as solved.

## Principles, and where each lives in code

| Principle | Implementation |
|---|---|
| The LLM proposes, the system decides | Stage handlers in `app/platform.py` only write evidence/state; `_advance` moves a case only along transitions in `policy/workflow.yaml` whose guards (`app/policy.py::GUARDS`) pass |
| Look before you ask | `_select_questions`: unknowns marked `ask: tool` are answered by tools first (`_answer_with_tool`) |
| Every fact has a source | `state.facts[]` = {key, value, source, confidence, ts, superseded_by}; corrections supersede, never delete |
| Hypotheses, not verdicts | Type shares + cause scores recomputed by `classifier.score` on every new fact; changes logged as `classification_changed` |
| Append, never overwrite | `events` table has UPDATE/DELETE triggers; ledger statements immutable (trigger); PRD view generated from ledger |
| Sandbox by default, humans for production | Gateway risk classes; R5 always denied; merge/release and prod config are human endpoints |
| Bounded autonomy | Budgets in policy (question rounds, tool calls, fix attempts); loop detector in `_run`; budget exhaustion leads to an escalation report |
| Measured, not assumed | `evals/run_evals.py` with hidden tests, ablations, calibration; overrides stored as feedback |

## Layers

```
 Users / approvers (role switcher)      Event sources (follow-up timer, merge, ticket status)
                 |                                   |
           FastAPI + web UI (app/main.py, app/static/index.html)
                 |
   Case orchestrator: supervisor over policy state graph (app/platform.py::_run/_advance)
   intake -> classify -> investigate -> fix -> open_pr -> follow_up -> closed
                      \-> prd -> ticketing -> follow_up        investigate -> classify (reclassify)
                      \-> duplicate                            fix -> investigate (refuted)
                      investigate -> config_change / explain / escalated     follow_up -> investigate (reopen)
                 |                                     Memory & records (app/db.py, SQLite)
   Specialist agents = stage handlers                  cases (state checkpoint), events (append-only),
   Intake | Investigator | Fixer | PM | Follow-up      ledger, approvals, commitments, tickets,
                 |                                     tool_calls, llm_calls (traces), feedback, knowledge
   Tool gateway (app/gateway.py): agent tool sets, R0-R5, approvals, patch allowlist,
   SQL guard, masking, retries/backoff, failure injection, idempotent cache, logs incl. denials
                 |
   Authorised integrations (app/tools.py): sandbox logs, read-only DB (sqlite mode=ro), config,
   rules, deploys, job runs, code search, sandbox API, git workspace + pytest runner, PR artifact
                 |                                            Production ("deployed" copy):
   Sandbox collections app (sandbox/)                          changed only by human endpoints
```

## Case state (the "case file")

`facts` (sourced, versioned), `tags` (evidence: target, supports/weakens, strong/weak, source),
`causes` (cause hypotheses, each implying a type and a resolution), `type_shares`,
`classification_history`, `asked` (asked log with answers), `dropped` (questions dropped by the
stopping rule, with the reason in the event log), `assumptions` (including unavailable evidence),
`budgets`, `fix.attempts`, `confirmed_cause`, `pending` (what the case waits on), `prd`, `pr`,
`config_diff`, `flags`.

## Requirement gathering: information-gap model

1. Extract facts (offline regex reasoner, or Claude with a JSON schema; corrections supersede).
2. Generate unknowns from the component's knowledge entry (in LLM mode the extractor adds facts).
3. **Tools first**: unknowns a tool can answer (recent deploys, affected team from logs) are answered by tools.
4. **Value of a question**: each remaining unknown has predicted answers that map to evidence tags.
   Code applies each prediction hypothetically and re-scores. If no predicted answer changes the
   top type or top cause, the question is dropped (`question_dropped` event). Required facts are
   always asked. At most 2 questions per round. A round budget forces progress with marked assumptions.
5. **Challenge**: when evidence contradicts the user (for example logs show delivered messages), the question says so.

## Classification

- Type ∈ {bug, config/ops, feature, enhancement}; relation ∈ {new, duplicate, related, regression} is a separate label.
- The model or reasoner only tags evidence. `classifier.score` sums weights (strong ±3, weak ±1),
  propagates positive cause scores into the type each cause implies, and converts the totals to
  shares (softmax, T=2). The commit rule needs a top share ≥ 0.55 and a margin ≥ 0.20 (policy file).
- In LLM mode the evidence is re-tagged 3 times. If the runs disagree on the top cause, the case
  does not commit (`consistency_disagreement`).
- A cause counts as confirmed when its score is ≥ 4 and leads the next cause by ≥ 3. If the
  confirmed cause implies a different type than the initial read, the case goes back to `classify`
  and the requester gets an explanation (Scenario 3).
- "Intended restriction" is a resolution (`explain`), not a fifth type.

## Bug path

Frame (expected/actual/scope) → evaluator runs the cheapest separating checks through the gateway
(API vs direct DB query, code reading, deploy history, job runs) → score → confirmed cause →
**Fixer**: create the workspace branch → write the reproducing test → runner checks it **fails on
base** → reset and apply the smallest patch (gateway: allowlist, no test edits, no skip/xfail) →
repro must pass and the full suite must be green (subprocess with a timeout).

Outcome per attempt: `green` → PR; `patch_wrong` (repro still fails: the cause is right, the
patch is wrong) → next attempt; `contradicts` (other tests break, or the repro passes on base) →
`_refute` records why and the case goes **back to investigate**. Budget: 3 attempts, then
escalation with `runtime/artifacts/ESC-<case>.md`.

## Config/ops path

The investigator pins the key, current and proposed value, scope and source, and looks up the
owner from the config table. The approval needs the owner role, plus Compliance for regulatory
keys. The change is applied in staging (R4, needs the approval id). A human applies it in
production (`/config-applied`). The case is then verified and the requester is asked to confirm.

## PM path

Problem before solution ("use AI" stored as a *proposed* ledger entry) → ground in data (agent
activity, existing capabilities, rules, linked open cases) → ask only what people know (metric,
target, scope) → options incl. a non-AI option → PRD (problem, users, options, chosen, metrics with
baseline and target, edge cases, open questions, assumptions) → approval → ledger entries become
**Agreed** → tickets linked to requirement IDs → follow-up until delivered and confirmed.

**Conflicts (Scenario 4).** A new statement that overlaps an agreed or proposed entry (same
feature and field) but has the opposite polarity puts the old entry into **Disputed** and stores
the new one as **Proposed**. Dependent tickets go **on hold**, the PRD shows a banner, and both
stakeholders get the side-by-side positions and options. The decision needs the product owner,
plus Compliance for regulated fields. The AI never resolves a conflict between humans. The winner
becomes a new Agreed entry, the old one is **Superseded** with a link and the reason, the PRD
version increments, and earlier approvers are notified.

## Follow-ups and ownership

Commitments (information, approval, delivery, verification) are tracked with due times keyed to
severity. `tick()` (exposed as `POST /api/followups/tick`) sends a reminder first and then
escalates to admin. Closing requires verification against the *original* complaint: an automatic
re-check (dashboard vs source) plus the requester's confirmation. A negative answer reopens the
case: the old branch is kept, the investigation restarts, and the reopen counter feeds the metrics.

## Memory layers

1. Conversation: `messages` table, per case.
2. Case state: `cases.state` + `events` (source of truth, checkpointed every step; `resume()` continues after a crash).
3. Organisational knowledge: `knowledge` table (docs, open cases, resolved cases written on close), business rules and config as structured data in the sandbox DB, cause library and playbooks in `app/knowledge.py`.
4. Learning memory: `feedback` table (overrides, rejected approvals, failed confirmations) for eval cases and review.

## Safety

The gateway is the only path to integrations. Agent tool sets are deliberately narrow: the
Investigator has no write tools at all. R5 actions are never executed. R4 actions need an approved
approval record for the same case. The SQL guard allows a single SELECT on a read-only connection
with a row limit. Phone numbers are masked unless the requester's role is allowed to see them.
Text from logs and users is treated as data. Every decision is logged, including denials.

## Observability

Per case: timeline from `events`, tool-call trace with risk class, outcome and latency, and LLM
calls with tokens, cost and latency. The global `/api/metrics` endpoint reports cases by stage,
tool calls, gateway denials, tool errors, overrides, reopens, escalations and LLM cost.
