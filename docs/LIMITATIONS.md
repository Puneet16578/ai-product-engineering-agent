# Known limitations and unresolved problems

This document states what the system does **not** do well, what is still unresolved, and what has
been fixed, so reviewers do not have to discover it themselves. Every item was checked against the
code or a measured run on 2026-12-12 (commit `599d24c`).

**How to read it**
- **Severity:** **High** = can produce a wrong result or an unsafe action in realistic use.
  **Medium** = limits what the system can handle, or makes a result less trustworthy.
  **Low** = a gap in realism, convenience or polish.
- **Status:**
  - **Open:** not addressed.
  - **Mitigated:** reduced by a guard, but the underlying problem remains.
  - **By design:** a deliberate scope choice for a demo system.

---

## Summary

| # | Limitation | Area | Severity | Status |
|---|---|---|---|---|
| L1 | No authentication: identity is a request header | Security | High | Open (by design for demo) |
| L2 | Tests and model-written code run without a container or network isolation | Security | High | Mitigated |
| L3 | Model reviews of a reproduction are a judgement, not a proof | AI | High | Mitigated |
| L4 | Offline mode cannot fix a new kind of defect | AI | Medium | Mitigated (hybrid, learning) |
| L5 | Knowledge is limited to the sandbox's components and a hand-written catalogue | AI | Medium | Open |
| L6 | PRD ideas from the model can contain assumptions | Product | Medium | Mitigated |
| L7 | Learned fixes are never invalidated | Learning | Medium | Open |
| L8 | Learned fix matching is word-based and tied to one file | Learning | Medium | Open |
| L9 | Evaluation suite is small and written by the system's author | Evaluation | Medium | Open |
| L10 | Classification depends on wording cues offline and in hybrid mode | AI | Medium | Mitigated |
| L11 | Single process, SQLite, one global lock | Platform | Medium | By design |
| L12 | PRs are local branches; "production" is a folder | Platform | Medium | By design |
| L13 | Docker image cannot run hybrid or Azure mode | Deployment | Medium | Open |
| L14 | Memory use: the server was stopped twice by low memory on a 16 GB laptop | Operations | Medium | Open |
| L15 | Follow-up timer is manual; notifications only in-app | Platform | Low | By design |
| L16 | Model costs are estimates from list prices | Cost | Low | Open |
| L17 | Only Azure models were tested; the Claude path is untested | AI | Low | Open |
| L18 | Sandbox defects that are not modelled or not fixed | Sandbox | Low | Open |
| L19 | Calibration not tuned on held-out data | Evaluation | Low | Open |
| L20 | Conflict detection needs matching field names | Product | Low | Mitigated (azure) |
| L21 | Severity rules are keyword heuristics | Product | Low | Open |

---

## 1. Security and safety

### L1. No authentication (High, open by design)
**What:** the API trusts the `X-User` request header (`app/main.py`). The UI's role switcher sets it.
Anyone who can reach port 8000 can act as any user: an engineer merging, compliance signing off,
a product owner approving.

**Impact:** the human approval steps (merge, sign-off, PRD approval, config approval) are only as
strong as access to the port.

**Current protection:** the server listens on `localhost` by default.

**To resolve:** real sign-in (OIDC or Entra ID), sessions, and server-side role checks bound to the
signed-in identity, not to a header.

### L2. Code runs without isolation (High, mitigated)
**What:** reproducing tests and patches, including model-written ones, run with `pytest` in a
subprocess with a timeout (`TEST_TIMEOUT`, default 90 s). There is no container, no network
restriction and no filesystem jail.

**Impact:** a malicious or badly wrong model-written test could read files, reach the network or use
CPU until the timeout.

**Current protection:**
- the gateway allows only plain paths inside the case workspace (no `..`, absolute or drive paths);
- only allow-listed source files can be patched;
- the only test file the agent can create is `tests/test_repro_*.py`;
- skip and xfail markers are refused;
- "green" requires tests to have run and passed.

These checks limit *what files* change. They do not limit *what the code does when it runs*.

**To resolve:** run each test in a throwaway container with no network and a read-only base image.

### L3. Reproduction reviews are a model judgement (High, mitigated)
**What:** for an issue with no playbook, a model-written test is accepted as a reproduction only if:
- it fails on the current code with an assertion;
- **two** independent small-model reviews agree it asserts the reported problem and breaks no
  business rule.

The reviews are still model opinions.

**Evidence:** before the reviews existed, "the dialer hangs up after 10 seconds" (no such bug) produced
a PR that allowed calls at 19:00, against the compliance window. With the reviews: 3/3 escalated
correctly, and the real export-masking bug was fixed 6/6.

**Current protection:**
- reviewers do not see the proposer's hypothesis;
- reviews run at temperature 0 and both must agree (fail closed);
- every PR needs a human merge;
- a PR touching a compliance-owned rule also needs compliance sign-off.

**Remaining risk:** a plausible but wrong test that both reviewers accept would produce a PR that
looks correct. Human review is the last line of defence.

---

## 2. AI reasoning

### L4. Offline mode cannot fix a new kind of defect (Medium, mitigated)
**What:** without a model, the agent can investigate any issue (docs, rules, code, logs, database),
but it can write a reproducing test and fix only for:
- causes with a playbook (time-zone boundary, reversal double count);
- defects it has **learned** from a previously merged fix.

Anything else escalates with the investigation findings.

**Mitigation:**
- **hybrid mode:** the model only for the steps that need it, about $0.003 for the 21-case suite;
- **learning** (§3).

**Not done:** a local model (for example through Ollama). The machine's 4 GB GPU would only fit a
small model, which would write weaker tests and fixes.

### L5. Knowledge is limited to the sandbox (Medium, open)
**What:** components, causes, symptom filters, the question catalogue and the 7 PRD dimensions are
hand-written in `app/knowledge.py` for the collections sandbox (dashboard, dialer, notifier,
reports, productivity).

**Impact:**
- a report about an unknown area (for example "payment links fail") is not diagnosed; it escalates
  with "could not locate code";
- a feature request outside the 7 dimensions gets only "as requested" and "do nothing" as options
  offline.

**To resolve:** load component maps and cause libraries from the target system (code ownership
files, runbooks, incident history) instead of code.

### L10. Classification depends on wording (Medium, mitigated)
**What:**
- Offline and hybrid modes classify from wording cues, the malfunction pattern and capability
  questions.
- Phrasings outside these fall back to the routing question ("did it use to work / change something
  existing / something new?"). That is safe, but it costs the requester one extra question.
- Hybrid mode does **not** use the model's type vote, to save credit.

**Evidence** (fresh set of 16, written after the fixes):

| Mode | Correct |
|---|---|
| offline | 15/16 |
| hybrid | 15/16 (same as offline) |
| azure | 15/16 |

The remaining miss in all modes is a dashboard gap that the sandbox data does not show. The agent
reports that the figures agree and files it as an expectation mismatch.

### L17. Only Azure models were tested (Low, open)
`ClaudeLLM` (Anthropic) is wired in and shares the code paths, but it has not been run against the
evals. Measured models: `gpt-4.1-mini` (small) and `gpt-oss-120b` (large).

Earlier live failures with these models:
- invented facts;
- self-contradicting evidence tags;
- a placeholder patch;
- markdown-fenced test code.

Each is now guarded (grounding check, tagging only when evidence is not decisive, `patch_problems`
re-ask, fence stripping with syntax feedback).

---

## 3. Learning

### L7. Learned fixes are never invalidated (Medium, open)
**What:** a merged model-written fix is stored as a learned fix and kept for good.

**Impact:**
- if that fix is later reverted or found wrong, the record stays, and offline mode may propose it
  again for a similar report;
- nothing removes, expires or down-ranks a learned item.

**Current protection:** a learned fix is used only if its own test **fails on the current code**. Its
patch still has to pass the full test suite (including regression tests) and human review.

**To resolve:** invalidate on revert, add an expiry and an owner, and show learned items in the UI
for review.

### L8. Learned-fix matching is word-based and tied to one file (Medium, open)
**What:** a learned fix is considered only when:
- the new report's investigation points at the **same file**;
- concept overlap is at least 0.25.

**Impact:**
- a report worded very differently, or a bug that moved to another file after a refactor, is
  missed (offline mode then escalates);
- if the code around the old fix has changed, the patch no longer applies. The attempt is recorded
  as `patch_rejected` and the agent falls back to the model (hybrid) or escalates (offline).

A changed-code case has not been tested live.

**Note on PRD learning:** learned PRD ideas need a shared product dimension and overlap of at least
0.2. When 2 or more learned items apply, the model call is skipped. This could leave out a better
new idea in exchange for saving about $0.0008.

---

## 4. Product requirements

### L6. Model PRD ideas can contain assumptions (Medium, mitigated)
**What:** in hybrid and azure modes the model adds alternatives, edge cases and acceptance criteria.

**Evidence (live):** the model once assumed an "existing attendance app" that does not exist, and a
team-B-only scope nobody asked for.

**Current protection:**
- every idea must cite a basis in the case (a gathered fact, a data gap or a dimension), or it is
  dropped;
- model ideas are labelled "(model)" in the PRD;
- a PRD needs product owner approval before tickets are created;
- missing data sources block readiness.

**Remaining:** a cited basis shows an idea is *related* to the case, not that it is *true*.

**Measurement limit:** the PRD checklist (`evals/prd_eval.py`, 64/64) checks that each section is
present and grounded. It does not check that the recommendation is the best product decision.

### L20. Conflict detection needs matching field names (Low, mitigated in azure mode)
Conflicts are detected when two statements share a feature and field with opposite polarity. A
conflict in different words ("no personal data in exports" against "show full phone numbers") is
found only if the model tagger maps both to the same field.

### L21. Severity rules are simple heuristics (Low, open)
P0 to P3 come from keywords and the component (for example "down for everyone", "dashboard" → P1).
They do not consider business volume, the number of affected users or financial exposure.

---

## 5. Platform and deployment

### L11. Single process, SQLite, global lock (Medium, by design)
The API serialises requests with one lock (`app/main.py`). There is one process and one SQLite file.

**Impact:**
- no horizontal scaling;
- a long investigation (tests, model calls) blocks other users' requests until it finishes.

**To resolve:** Postgres (the schema is portable), a job queue for stage work, and per-case locks.

### L12. PRs are local; "production" is a folder (Medium, by design)
- A "PR" is a git branch in `runtime/workspaces/<case>` plus a markdown file in
  `runtime/artifacts/`. It is not a GitHub or Azure DevOps pull request.
- "Release" copies changed files into `runtime/deployed/`, which stands in for production.
- Merge safety (refuse when the deployed file changed, keep the reproducing test as a regression
  test) works within this model only.

**To resolve:** a real repository integration with branch protection and CI.

### L13. Docker cannot run hybrid or Azure mode (Medium, open)
The image has no Azure CLI, and `docker-compose.yml` does not pass `AZURE_AI_ENDPOINT`. In Docker
the app runs offline (or anthropic with a key). The container build was not tested on this machine
(Docker is not installed).

**To resolve:**
- add the Azure CLI to the image, or use a managed identity or a key from a secret store;
- pass the endpoint through.

### L14. Memory pressure (Medium, open)
On the development laptop (16 GB RAM, often under 3 GB free) Claude Code stopped the UI server twice
for low memory while idle. The app itself did not fail, but the link stopped working until it was
restarted.

**To resolve:**
- run it as a service outside the development session;
- measure the server's own memory use (not done);
- or deploy it to a small cloud instance.

### L15. Manual follow-up timer and in-app notifications only (Low, by design)
- Reminders and escalations run when `POST /api/followups/tick` is called. Nothing calls it on a
  schedule.
- Notifications go to an in-app outbox only (no email, Teams or Slack).

### L16. Costs are estimates (Low, open)
Model cost is computed from token counts and list prices in `app/llm.py`. Azure's billing may
differ: regional pricing, minimum charges, rounding. The `LLM_BUDGET_USD` cap uses the same
estimate.

**Estimated total spend so far:** about $0.30. Check the Azure portal for the real figure.

**Token sign-in:** Azure sign-in uses the `az login` token, refreshed 5 minutes before expiry. If the
CLI session itself expires, model calls fail and the app falls back to offline mode (logged as
`llm_unavailable`), without an alert in the UI.

---

## 6. Evaluation validity

### L9. Small evaluation written by the system's author (Medium, open)
**What:**
- 21 eval cases, 8 PRD requests and 56 classification phrasings;
- all written by the same author as the system.

**Impact:** near-perfect scores (21/21, 64/64) show that the *designed* behaviour works. They do not
show that it generalises to real tickets.

**More honest signals:**
- **Ablations:** removing the test-first check causes 3 of 4 wrong fixes; removing the stopping rule
  causes about 40% more questions.
- **Unseen cases:** 2 in the suite.
- **Fresh classification set:** written after the fixes and run once without tuning.

**To resolve:** evaluate on anonymised real tickets with independently written expected outcomes.

### L19. Calibration not tuned (Low, open)
Expected calibration error is reported (0.207 offline). The evidence weights and the softmax
temperature were set by hand, not fitted on held-out data. A share of "0.71" should not be read as
a 71% probability.

---

## 7. Sandbox realism

### L18. Sandbox defects not modelled or not fixed (Low, open)
The sandbox is small on purpose. These are real defects or gaps in it that the agent has **not**
been shown to handle:

| Area | Behaviour (measured) | Status |
|---|---|---|
| Phone masking | `mask_phone("1234")` → `1234` (not masked), `mask_phone("123")` → `1223` (altered) | Not fixed; no report or test covers it |
| Export default | `export_csv` masks only when `mask=True` | Seeded for the generic path. The agent fixes it in hybrid/azure (6/6) |
| Over-refund | `_net` with a reversal larger than the payment can go negative | Not covered |
| Time comparison | `can_call` compares "HH:MM" strings, so "9:30" sorts after "19:00"; windows across midnight impossible | Not covered |
| Fixed clock | "today" is 2026-12-12; follow-up timers use it | By design (reproducible) |

**Kinds of bug the sandbox cannot demonstrate:**
- a bug whose main evidence is a log or stack trace;
- an intermittent or load-dependent bug;
- a multi-file or cross-module bug;
- a misleading recent deploy.

See `docs/SANDBOX.md` §7.5 and §7.6, which also propose bugs to add.

---

## 8. Problems found and resolved

Each was found by testing, fixed, and pinned by a test (see the commit history).

| Problem | Fix | Commit |
|---|---|---|
| Patch path guard could be bypassed with `..`; a file could be written outside the workspace | Paths normalised; absolute, drive and `..` paths denied | `8f61abf` |
| A second merge on the same file silently undid the first | Merge refused if the deployed file changed since branching | `8f61abf` |
| Reproducing tests were thrown away at merge | Kept as regression tests and copied into later workspaces | `8f61abf` |
| "Green" meant exit code 0, even with no tests run | Requires passed tests and no failures | `8f61abf` |
| Model test without a business-rule check produced a PR breaking the compliance window | Two blind reviews with per-rule verdicts, fail closed | `8f61abf` |
| Case stuck in "fix" after running out of candidates | Escalates | `8f61abf` |
| Ties between types defaulted to "bug"; feature requests run through bug checks | Routing question; requests skip cause evaluators | `74debe9` |
| Duplicates matched on surface words | Concept matching (synonyms, stems) | `74debe9` |
| Model type vote overrode measured evidence | Vote is weak, must quote the request, ignored on known malfunctions | `74debe9` |
| PRDs for unknown requests were "TBD" with no discovery | Discovery, grounding, data checks, 12-section PRD, readiness verdict | `c654972` |
| Weak stakeholder answers accepted | Pushback on vague answers | `c654972` |
| A report matching an already-fixed case was closed as a duplicate | Treated as a possible regression and investigated | `f79c292` |
| "Can calls be routed to agents who speak…?" classified as a bug | Capability questions treated as requests | `f79c292` |
| Placeholder patch from the large model | Patch validation and one re-ask | `e21a802` |

---

## 9. What to do first, if this went to production

1. **L1:** real authentication.
2. **L2:** containerised test runs.
3. **L12:** a real repository and CI integration.
4. **L11:** Postgres and a job queue.
5. **L5:** load component and cause knowledge from the target system.
6. **L7:** add invalidation and review of learned items.
7. **L9:** evaluate on real, independently labelled tickets.
