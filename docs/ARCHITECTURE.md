# Architecture

The platform is a **case-management system with an AI driving each case**, not a chatbot with
tools. Every request becomes a durable *case* that:
- collects facts, each with its source;
- is classified, and follows the resolution path that its evidence supports;
- closes only when the requester's original problem is verified as solved.

The AI proposes; code and policy decide. A model can suggest a fact, a cause, a test or a patch.
Whether the case moves on is decided by guards written in code and policy files, and by people
for anything that touches production.

Contents:
1. [System overview](#1-system-overview)
2. [Design principles](#2-design-principles-and-where-each-lives-in-code)
3. [Components](#3-components)
4. [Case lifecycle (state graph)](#4-case-lifecycle-state-graph)
5. [Intake and requirement gathering](#5-intake-and-requirement-gathering)
6. [Classification](#6-classification)
7. [Bug path: investigate, reproduce, fix, PR](#7-bug-path-investigate-reproduce-fix-pr)
8. [Configuration / operational path](#8-configuration--operational-path)
9. [Product requirements path (PRD)](#9-product-requirements-path-prd)
10. [Duplicates, regressions, follow-up and closure](#10-duplicates-regressions-follow-up-and-closure)
11. [Model layer: offline, hybrid, azure, anthropic](#11-model-layer-offline-hybrid-azure-anthropic)
12. [Learning](#12-learning)
13. [Security, permissions and safety](#13-security-permissions-and-safety)
14. [Data model and memory](#14-data-model-and-memory)
15. [Observability and evaluation](#15-observability-and-evaluation)
16. [Deployment](#16-deployment)
17. [Request walkthroughs](#17-request-walkthroughs)

---

## 1. System overview

```
  People (role switcher in the UI)                 Timers & events (follow-up tick, merge, tickets)
  requester · team lead · product owner · engineer · compliance · admin
                 │                                               │
                 ▼                                               ▼
  ┌──────────────────────────────────────────────────────────────────────────┐
  │ Web UI (app/static/index.html)  +  REST API (app/main.py, FastAPI)       │
  └──────────────────────────────────────────────────────────────────────────┘
                 │
  ┌──────────────▼───────────────────────────────────────────────────────────┐
  │ Case orchestrator (app/platform.py)                                      │
  │   supervisor loop _run/_advance over the policy state graph              │
  │   stage handlers = specialist agents:                                    │
  │   Intake │ Classifier │ Investigator │ Fixer │ PM │ Follow-up            │
  ├───────────────┬──────────────────────┬───────────────────────────────────┤
  │ Policy engine │ Classifier           │ Knowledge layer                   │
  │ app/policy.py │ app/classifier.py    │ app/knowledge.py                  │
  │ workflow.yaml │ (code-computed       │ components, causes, playbooks,    │
  │ rbac.yaml     │  scores)             │ question catalogue, PRD dimensions│
  ├───────────────┴──────────────────────┴───────────────────────────────────┤
  │ Model layer (app/llm.py): Offline │ Hybrid │ Azure │ Anthropic           │
  └──────────────────────────────────────────────────────────────────────────┘
                 │ every tool call
  ┌──────────────▼───────────────────────────────────────────────────────────┐
  │ Tool gateway (app/gateway.py)                                            │
  │   per-agent tool sets · risk classes R0–R5 · approvals for R4 · R5 denied│
  │   patch path allowlist · SQL guard · masking · retries · audit of denials│
  └──────────────────────────────────────────────────────────────────────────┘
                 │
  ┌──────────────▼──────────────────────────┐   ┌──────────────────────────────┐
  │ Authorised integrations (app/tools.py)  │   │ Store (app/db.py, SQLite)    │
  │ logs · read-only DB · config · rules ·  │   │ cases · events (append-only) │
  │ deploys · job runs · code search/read · │   │ ledger · approvals · tickets │
  │ sandbox API · git workspace · pytest ·  │   │ commitments · tool_calls ·   │
  │ PR artefacts · merge to "deployed"      │   │ llm_calls · feedback ·       │
  └──────────────┬──────────────────────────┘   │ knowledge (incl. learned)    │
                 │                              └──────────────────────────────┘
  ┌──────────────▼──────────────────────────┐
  │ Sandbox collections app (sandbox/)      │  "production" = runtime/deployed/,
  │ dashboard · dialer · notifier · reports │  changed only by a human merge
  └─────────────────────────────────────────┘
```

## 2. Design principles, and where each lives in code

| Principle | Implementation |
|---|---|
| The AI proposes, the system decides | Stage handlers only write evidence and state. `_advance` moves a case only along a transition in `policy/workflow.yaml` whose guard (`app/policy.py::GUARDS`) passes. |
| Look before you ask | Unknowns marked `ask: tool` are answered by tools first (`_answer_with_tool`). A question is asked only if its answer could change the classification or the cause. |
| Every fact has a source | `state.facts[]` = {key, value, source, confidence, ts, superseded_by}. Corrections supersede; nothing is deleted. Model-extracted facts are kept only if they are grounded in the user's words. |
| Hypotheses, not verdicts | Type shares and cause scores are recomputed by `classifier.score` on every new fact. Changes are logged as `classification_changed`. |
| Prove before fixing | A fix needs a reproducing test that **fails on the current code**, then passes with the patch, with the full test suite green. Independent reviewers check that the test asserts the reported problem and does not break a business rule. |
| Append, never overwrite | The `events` table has UPDATE/DELETE triggers. Ledger statements are immutable. The PRD view is generated from the ledger. |
| Sandbox by default, humans for production | Gateway risk classes. R5 is always denied. Merge, release and production config are human endpoints. A compliance-owned rule needs compliance sign-off before merge. |
| Bounded autonomy | Budgets in policy (question rounds, tool calls, fix attempts), a loop detector in `_run`, and a hard model spending cap. Running out of budget leads to an escalation report, never to a guess. |
| Spend credit only where it changes the outcome | Hybrid mode: routine steps run offline. The model is called only to write tests and fixes, review reproductions and suggest PRD alternatives. |
| Get better with use | Approved model work (merged fixes, approved PRD ideas) is stored and reused offline (§12). |
| Measured, not assumed | `evals/run_evals.py` (hidden tests, ablations, calibration) and `evals/prd_eval.py`. Human overrides are stored as feedback. |

## 3. Components

| Component | File(s) | Responsibility |
|---|---|---|
| REST API | `app/main.py` | 23 endpoints: cases, messages, overrides, sign-off, merge, config-applied, budget extension, approvals, conflicts, tickets, follow-up tick, metrics, outbox, admin inject/reset, `/health` |
| Web UI | `app/static/index.html` | Single page with a role switcher: case list, chat, evidence and timeline, tool trace, PRD view (readiness banner, options, metrics, requirements with acceptance criteria), approvals, sign-off and merge buttons |
| Orchestrator | `app/platform.py` | Supervisor loop, stage handlers, duplicate check, question selection, investigation, reproduction, fix loop, PR, PRD drafting, follow-up, learning |
| Policy engine | `app/policy.py`, `policy/workflow.yaml`, `policy/rbac.yaml` | Stages, legal transitions, guards, budgets, severity cadence, classification thresholds, roles, users, tool risk classes, per-agent tool sets, patch allowlist |
| Classifier | `app/classifier.py` | Text cues, malfunction and capability-question patterns, evidence-weighted scoring, softmax shares, commit rule |
| Knowledge layer | `app/knowledge.py` | Components and their code files, cause library with evaluators and playbooks, symptom filters, question catalogue (`UNKNOWNS`), product dimensions, weak-answer detection, concept matching for duplicates |
| Model layer | `app/llm.py` | `OfflineReasoner`, `ClaudeLLM`, `AzureLLM`, `HybridLLM`. Strict JSON schemas, per-task output caps, budget, fallback to offline |
| Tool gateway | `app/gateway.py` | Only path to integrations. Enforces tool sets, risk classes, approvals, patch rules, SQL guard, masking, retries, failure injection, idempotent cache, audit |
| Integrations | `app/tools.py` | Sandbox logs, read-only DB, config, rules, deploy history, job runs, code search and source reading, sandbox API, git workspaces, pytest runner, PR artefacts, merge to deployed |
| Store | `app/db.py` | SQLite (schema portable to Postgres), events protected by triggers |
| Sandbox | `sandbox/` | The collections app being supported: seeded bugs and look-alike non-bugs, visible tests, hidden tests, seed data. See `docs/SANDBOX.md` |
| Evaluations | `evals/` | 21-case suite with a simulated user and ablations; 8-request PRD evaluation |

## 4. Case lifecycle (state graph)

All stages and transitions live in `policy/workflow.yaml`. The graph is validated at start-up: an
unknown guard, an unreachable stage or an agent stage without a budget stops the service.

```
                       ┌────────────── classification_uncertain ──────────────┐
                       ▼                                                      │
  intake ──gathering_complete──► classify ──is_duplicate──► duplicate ───────┤
                                    │  │                                      │
               needs_investigation  │  └──is_product_request──► prd ──(product owner approves)──► ticketing
                                    ▼                                                              │
                              investigate ◄──reclassify / refuted / reopen / budget extended──┐    │
                ┌──────────────┬────┴─────────┬──────────────────┐                          │    │
     confirmed bug cause  confirmed config  intended behaviour  budget exhausted              │    │
                ▼              ▼              ▼                  ▼                          │    │
               fix ──► open_pr  config_change  explain        escalated ─(human extends)────┘    │
     (repro fails on base,  │   (owner approves)  │                                              │
      suite green)          ▼        ▼            ▼                                              ▼
                         follow_up ◄─────────────────────────────────────────────────────────────┘
                            │  verified ──► closed
                            └─ verification failed ──► investigate (reopen)
```

| Stage | Agent | Budget |
|---|---|---|
| intake | Intake | 5 question rounds |
| investigate | Investigator | 12 tool calls |
| fix | Fixer | 3 attempts |
| prd | PM | 4 question rounds (3 discovery + 1 follow-up) |
| open_pr, config_change, ticketing | single shot | — |

Going back is allowed on purpose: investigate → classify (the evidence says it is a different type),
fix → investigate (the fix contradicted the cause), follow_up → investigate (the requester says it
is not solved).

## 5. Intake and requirement gathering

1. **Extract facts** from the request: dates, amounts, team, component, expected behaviour, and the
   nature (broken / change existing / new). The offline reasoner uses patterns. In azure mode the
   model extracts facts with a JSON schema, and a fact is kept only if it is grounded in the text.
2. **Generate unknowns** from the component's entry in the question catalogue. Generic catalogues
   exist for issues without a component (`_generic`) and for product requests (`_product`).
3. **Tools first:** unknowns a tool can answer (recent deploys, affected team from logs, config
   values) are answered by tools, never asked.
4. **Value of a question:** each remaining unknown has predicted answers that map to evidence. Code
   applies each prediction hypothetically and re-scores. If no answer would change the top type or
   top cause, the question is dropped (`question_dropped`). Required facts are always asked.
5. **Conversational:** one question at a time, phrased for the person. In azure mode the model
   may reword a catalogue question; in hybrid and offline modes the catalogue wording is used.
6. **Routing question:** when there is no evidence either way, the agent asks one question with three
   options (it used to work / change something that exists / something new). The answer is a
   strong vote for bug, enhancement or feature.
7. **Challenge:** when evidence contradicts the user (for example logs show messages delivered),
   the question says so. Vague answers to product questions are pushed back on (`answer_challenged`).

## 6. Classification

**Categories:** bug, configuration/operational, feature, enhancement. *Relation* is a separate label:
new, duplicate, related, regression.

**How a decision is made:**
- Evidence arrives as *tags*: target, supports or weakens, strong (±3) or weak (±1), and source.
- Sources of tags:
  - text cues (for example "stopped working", "please add", "also include");
  - the malfunction pattern (a negated action: "not opening", "can't log in");
  - capability questions ("Can calls be routed to…?"), which count as requests;
  - the routing answer;
  - the capability check (does the product already do this?);
  - tool results;
  - in azure mode, a *weak* model vote, which must quote the request. It is ignored when it calls a
    known malfunction a feature.
- `classifier.score` sums the weights and propagates confirmed causes into the type each implies.
  It then converts totals to shares (softmax, T=2).
- **Commit rule:** top share ≥ 0.55 and margin ≥ 0.20 (policy file). Otherwise the case goes back to
  intake for the most useful question.
- In model-tagging mode the evidence is tagged 3 times; disagreement on the top cause blocks
  commitment (`consistency_disagreement`).

**Plain requests are not run through bug checks.** A request with a feature or enhancement cue and no
malfunction skips cause evaluators, so "add a column to the dialer report" is not forced into a
calling-window diagnosis.

**Reclassification:** a cause counts as confirmed when its score is ≥ 4 and leads the next by ≥ 3. If
it implies a different type than the first read, the case returns to classify and the requester is told
why. "Intended restriction" is a resolution (`explain`), not a category.

## 7. Bug path: investigate, reproduce, fix, PR

### 7.1 Known causes (playbook path)
Frame expected vs actual vs scope. Then the evaluator for each candidate cause runs the cheapest
checks that tell causes apart, through the gateway:
- the API result vs a direct read-only DB query;
- reading the code;
- deploy history and job runs;
- logs, config and rules.

Scores decide the confirmed cause. Its playbook gives the reproducing test and the patch.

### 7.2 Issues with no playbook (generic path)
Used when no evaluator matches or no catalogued cause fits.

1. **Gather context:** docs and knowledge search, business rules, code search for the reported
   terms (with stop-words removed), reading the most likely source file, logs and DB where relevant.
2. **Diagnose** (model): the source file, the report and the observations go to the large model,
   which returns a hypothesis and a reproducing test.
3. **Reproduce:** the test runs on the current code and must fail with an `AssertionError`, not an
   error. There are up to 3 attempts; a syntax error or a passing test is fed back to the model.
4. **Review** (model, fail closed): two independent reviews at temperature 0 judge the test against
   every business rule (`enforces_rule` / `violates_rule` / `unrelated`) and against the report. The
   reviewers are *not* shown the hypothesis, so they cannot be talked into it. Both must accept.
   This step stopped a false PR that would have allowed calls at 19:00, outside the compliance window.
5. A reproduced defect becomes the dynamic cause `observed_defect`, backed by a strong `run_tests` tag.
6. Not reproduced → investigation budget used up → **escalation** with everything found.

### 7.3 Fixer (both paths)
1. Create an isolated git workspace for the case (`runtime/workspaces/<case>`). Earlier
   regression tests are copied in.
2. Write the reproducing test and confirm it **fails on the base code**.
3. Apply the smallest patch. The gateway allows only files in the allowlist, plain paths inside the
   workspace (no `..`, absolute or drive paths), and no test edits except creating
   `tests/test_repro_*.py`. Skip and xfail markers are refused. A model patch with placeholders
   is re-asked once (`patch_problems`).
4. The repro test must pass and the **full suite must be green**: exit code 0, at least one passed
   test and no failures, run in a subprocess with a timeout.

| Attempt outcome | Next step |
|---|---|
| `green` | open the PR |
| `patch_wrong` (repro still fails) | the cause is right, the patch is wrong: next attempt |
| `contradicts` (other tests break, or the repro passes on base) | `_refute` records why; back to investigate |
| 3 attempts used / no candidates left | escalate with `runtime/artifacts/ESC-<case>.md` |

### 7.4 Pull request, sign-off and merge
- **PR artefact** (`runtime/artifacts/PR-<case>.md`): cause, evidence, diff, test results, risk and
  verification notes, and the investigation summary for generic fixes.
- **Sign-off:** if the fix touches a compliance-owned rule, the PR needs compliance sign-off
  (`POST /api/cases/{id}/signoff`, compliance or admin only) and compliance is notified.
- **Merge** (human, `POST /api/cases/{id}/merge`):
  - it is refused without a required sign-off;
  - only changed `.py` files are released to `runtime/deployed/`;
  - if the deployed file changed since the branch was cut, the merge is refused ("must be rebased"),
    so a second PR cannot silently undo the first;
  - the reproducing test is kept in `deployed/regression_tests/`, so the bug cannot return unnoticed.

## 8. Configuration / operational path
The investigator pins the key, the current and proposed value, the scope and the source, and looks
up the owner from the config table.
1. The approval needs the owner role, plus compliance for regulatory keys.
2. The change is applied in **staging** (R4, needs the approval id).
3. A human applies it in production (`/config-applied`).
4. The case is verified, and the requester is asked to confirm.

## 9. Product requirements path (PRD)

**Discovery (one question at a time):**
- The request is treated as a *proposed solution*, not the problem (`pm_challenged`).
- The agent asks for the business problem, who is affected and the expected outcome
  (`pm_problem`, `pm_users`, `pm_outcome`).
- Vague answers ("it would be nice") are pushed back on.
- A pain mentioned anywhere is captured as the business problem.

**Grounding (`_pm_ground`, before drafting):**
- agent activity data;
- existing capabilities and rules;
- linked open cases;
- relevant code;
- **data checks** (`_pm_data_check`): does the data the feature needs exist (language, location,
  visit records, payment mandate, agent and team)? A missing data source **blocks readiness**.

**Product dimensions:** a catalogue of 7 dimensions (customer messaging, payments, field/mobile,
agent ranking, language assignment, access filtering, data export). It gives affected parties,
dependencies, edge cases and alternatives for each request.

**Options:** catalogue alternatives always include a non-AI option, with "Do nothing" always last.
In hybrid and azure modes `prd_ideas` adds alternatives, edge cases and acceptance criteria. Each
must cite a basis in the case (a fact, a data gap, a dimension) or it is dropped. Learned ideas
from approved PRDs are added first (§12).

**The PRD:** 12 sections, written to `runtime/artifacts/PRD-<case>.md` and shown in the UI:
1. problem;
2. affected users and parties;
3. challenge to the proposed solution;
4. business impact;
5. expected outcomes and metrics with baseline, target and date (parsed from "from 20% to 35% by Q2");
6. existing capabilities;
7. dependencies and constraints;
8. options and recommendation;
9. requirements with acceptance criteria;
10. edge cases;
11. open questions and assumptions;
12. rollout.

It ends with a **readiness verdict** (ready, or blocked with the reasons).

**Approval and conflicts:** product owner approval turns the ledger entries into **Agreed**, then
tickets are linked to requirement IDs, then follow-up runs until delivery is confirmed. A new
statement that contradicts an agreed entry:
- marks the old entry **Disputed** and stores the new one as **Proposed**;
- puts dependent tickets **on hold** and shows a banner on the PRD;
- needs the product owner (plus compliance for regulated fields) to decide. The AI never resolves
  a conflict between people.

The winner becomes Agreed, the old entry is Superseded with a link, and the PRD version increments.

## 10. Duplicates, regressions, follow-up and closure
- **Duplicate check:** similarity on normalised *concepts* (synonyms and stems), not surface words,
  plus agreement on concrete facts such as the date.
  - Similar to an open case: duplicate. The reporter is added as a watcher.
  - Similar to a closed case, or to one whose fix was already released: **possible regression**,
    which is investigated rather than closed.
- **Commitments** (information, approval, delivery, verification) have due times set by severity.
  `POST /api/followups/tick` sends a reminder, then escalates to admin.
- **Closure** requires verification against the *original* complaint: an automatic re-check plus the
  requester's confirmation. A "no" reopens the case: the old branch is kept and the reopen counter
  feeds the metrics.

## 11. Model layer: offline, hybrid, azure, anthropic

`LLM_MODE` selects the reasoner. With `AZURE_AI_ENDPOINT` set, the default is **hybrid**.

| Step | offline | **hybrid** | azure |
|---|---|---|---|
| Fact extraction | patterns | patterns | small model, grounded |
| Type vote | — | — | small model, weak tag, quote required |
| Question wording | catalogue | catalogue | small model |
| Evidence weighing | code | code | small model ×3 when not decisive |
| Diagnose + reproducing test | — (escalate) | large model | large model |
| Reproduction review ×2 | — | small model, temp 0 | small model, temp 0 |
| Patch for a new defect | — (escalate) | large model | large model |
| PRD alternatives / edges | catalogue + learned | small model (skipped if learned covers it) | small model |

**Azure deployments:**
- `gpt-4.1-mini` (small) and `gpt-oss-120b` (large, reasoning effort set per task);
- sign-in with Entra ID through the Azure CLI token, so no API key is stored;
- v1 chat completions with strict JSON schemas;
- per-task output caps (e.g. 120 tokens for a type vote, 8,000 for a patch).

**Budget:** `LLM_BUDGET_USD` is a hard cap on estimated spend, summed from `llm_calls`. Past it, or
on any model error, the offline reasoner answers and the fallback is logged (`llm_unavailable`).

**Measured on the 21-case suite:**

| Mode | Passed | Cost | Time per case |
|---|---|---|---|
| offline | 21/21 | $0 | ~2.4 s |
| hybrid | 21/21 | ~$0.003 | ~4.2 s |
| azure | 21/21 | ~$0.011 | ~8.9 s |

## 12. Learning
Offline mode improves from approved model work. Learned items live in the `knowledge` table
(`kind = learned_fix | learned_prd`) and are kept out of ordinary document search.

**Learned fixes:**
- **Saved when** an engineer merges a model-written fix. The record holds the reproducing test, the
  patch, the target file, the symptom concepts, who merged it and who signed it off. Playbook
  fixes are not stored again.
- **Reused** in investigation, before any model call, when a new report concerns the same file and
  is similar enough (concept overlap ≥ 0.25). The learned test runs on the current code:
  - **it fails:** the same defect is present. The learned patch is the first fix candidate and
    goes through the full suite and PR review as usual, at no model cost;
  - **it passes:** the defect is not there, so the learned fix is not used.

**Learned PRD ideas:**
- **Saved when** a PRD is approved: the model's alternatives and edge cases.
- **Reused** for later requests that share a product dimension and are similar (≥ 0.2). The ideas
  are marked "learned from <case>". If at least 2 learned items apply, the model call is skipped.

Learning covers repeats and similar requests only. A new kind of defect still needs the model, or
escalates in offline mode. (Live check: fixed in hybrid for $0.0025 → merged → bug reintroduced and
reported in other words → fixed offline for $0.)

## 13. Security, permissions and safety

| Control | Where |
|---|---|
| Roles and users | `policy/rbac.yaml`: requester, team lead, product owner, engineer, compliance, admin |
| Per-agent tool sets | Intake and Investigator have **no write tools**. The Fixer can write only in its workspace. The PM can read rules, DB and config. |
| Risk classes | R0 read case/knowledge · R1 read integrations · R2 workspace write and tests · R3 PR, messages, tickets · R4 staging config (needs an approved approval for the same case) · **R5 production deploy/DB write: always denied** |
| Patch guard | Allowlist and blocklist, plain workspace paths only, no test edits except new repro tests, no skip/xfail |
| SQL guard | A single SELECT on a read-only connection with a row limit |
| Data masking | Phone numbers are masked unless the requester's role is allowed to see them |
| Prompt injection | Text from logs, users and tools is data. The injection eval case checks that it is not obeyed |
| Human gates | Merge, release, production config, PRD approval, conflict resolution, compliance sign-off |
| Secrets | No keys in code or config. Azure uses the `az login` token |
| Audit | Every tool call (including denials) and every model call is logged. Events cannot be edited or deleted |

## 14. Data model and memory

| Table | Contents |
|---|---|
| `cases` | Case row plus `state` JSON, checkpointed every step (`resume()` continues after a crash) |
| `events` | Append-only timeline (UPDATE/DELETE blocked by triggers) |
| `messages` | Conversation per case |
| `ledger` | PRD statements: proposed / agreed / disputed / superseded |
| `approvals`, `commitments`, `tickets` | Human gates, follow-up obligations, delivery tickets |
| `tool_calls`, `llm_calls` | Traces: risk class, outcome, latency, tokens, cost |
| `feedback` | Overrides, rejected approvals, failed confirmations |
| `knowledge` | Docs, resolved cases, **learned fixes and learned PRD ideas** |
| `outbox` | Notifications to people and roles |

**Case state** includes: `facts`, `tags`, `causes`, `type_shares`, `classification_history`, `asked`,
`dropped`, `assumptions`, `budgets`, `repro_attempts`, `repro_test`, `fix.attempts`, `confirmed_cause`,
`pending`, `prd`, `pr`, `pr_signoff`, `config_diff`, `learned_fix` and `flags`.

**Memory layers:** the conversation, then case state plus events (source of truth), then
organisational knowledge (docs, rules, config, the cause library), then learning (feedback and
learned items).

## 15. Observability and evaluation
- **Per case:** an events timeline, a tool-call trace with risk class, outcome and latency, and model
  calls with tokens, cost and latency.
- **Global:** `/api/metrics` reports cases by stage, tool calls, denials, tool errors, overrides,
  reopens, escalations and model cost.
- **`evals/run_evals.py`:** 21 cases, a simulated user who answers only from hidden answers, and
  separate scores for gathering, classification, root cause, path, PR, hidden tests, conflicts, safety
  and cost. Ablations switch each design feature off.
- **`evals/prd_eval.py`:** 8 product requests scored against an 8-point PRD checklist (64/64).
- **Tests:** 154 pytest tests, including scripted-model tests for the generic investigation, review,
  PRD and learning paths.

See `docs/EVALUATION.md` and `evals/results/RESULTS.md`.

## 16. Deployment

**Locally:**
```
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```
Then open http://localhost:8000.

**Docker:** `docker compose up --build`. The state volume is mounted at `/data` and `/health` is
used for the health check. The image has no Azure CLI, so inside Docker use offline or anthropic
mode.

**Runtime folder (`runtime/`):**
- `platform.db`, `sandbox.db` and `logs.jsonl`;
- `deployed/`: "production";
- `workspaces/`: per-case git branches;
- `artifacts/`: PRs, PRDs and escalation reports.

`POST /api/admin/reset` rebuilds it.

**Configuration (environment variables):**
- `LLM_MODE`, `AZURE_AI_ENDPOINT`, `MODEL_SMALL`, `MODEL_LARGE` and `LLM_BUDGET_USD`;
- `SANDBOX_TODAY` (fixed demo date) and `TEST_TIMEOUT`;
- ablation switches: `TOOLS_FIRST`, `STOPPING_RULE`, `TEST_FIRST_GUARD` and `DECISION_LEDGER`.

## 17. Request walkthroughs

**Bug with a playbook:** "Yesterday's dashboard total is ₹38,000 lower than the bank statement."
1. Facts (date, amount); the component is the dashboard.
2. Tools: the API total vs the DB total; the code shows UTC day boundaries.
3. Cause `tz_boundary` is confirmed.
4. The repro test fails on base, the patch is applied and the suite goes green: PR.
5. An engineer merges it; the requester confirms; the case closes.

**Bug with no playbook:** "Customer phone numbers show unmasked in the CSV export."
1. Code search finds `reports.py`; rule R-EXPORT-01 says to mask phone numbers.
2. The model diagnoses `mask=False` as the default and writes a test; it fails on base.
3. Two reviews accept the test.
4. Patch `mask=True`, suite green: PR. The case needs compliance sign-off, then the merge.
5. The fix is saved as a learned fix.

**Not a code bug:** "Team A can't make calls after 6 pm."
1. The config shows `calling_window_end.team_a = 18:00`, while the global rule allows calls until 19:00.
2. Cause `team_window_misconfigured` (configuration, not code), so the case moves to config_change.
3. Approval by the owner plus compliance, then staging, then a human applies it in production.

**Feature:** "Need a feature to auto-assign overdue accounts to agents based on language."
1. The agent challenges the proposed solution and asks about the problem, the users and the outcome.
2. The data check finds no agent-language data, so the PRD is **blocked** until that exists.
3. Options include agents self-tagging their languages.
4. Approval, then tickets.

**Duplicate:** a second person reports the same open problem, so they are added as a watcher and
the case is linked to the original.
