# Known limitations and unresolved problems

Stated plainly, so reviewers do not have to discover them.

## Reasoning coverage
- **The offline reasoner only knows the sandbox's components** (dashboard, dialer, notifier,
  reports, productivity). Fact extraction uses regex, and causes come from a hand-written library
  with evidence evaluators. A problem about an unseen component (for example payment links) is
  correctly *not* diagnosed: the case escalates or asks for triage instead. It is still not
  handled the way a strong LLM could handle it.
- **LLM mode has been evaluated only with small Azure models** (gpt-4.1-mini, gpt-oss-120b; 21/21
  eval cases, about $0.005). Claude mode (`ClaudeLLM`) is wired in but untested. The numbers in
  `evals/results/` are for offline mode. Two failure modes seen live and now guarded: the small model
  invented facts to fill slots (LLM facts must now be grounded in the user's words), and its evidence
  re-tagging disagreed with itself and overrode a measured fingerprint (it now runs only when the
  code-computed evidence is not decisive). With the playbooks disabled, gpt-oss-120b wrote correct fixes
  for both seeded bugs (repro fails on base, passes with the fix, hidden tests pass), but in a separate
  call it returned a placeholder patch; proposals are now checked (verbatim `old`, valid Python, a
  `test_` function) and re-asked once before they cost a fix attempt.
- The eval suite is small (21 cases) and was written by the same author as the system, so the
  near-perfect scores show that the designed behaviour works, not that it generalises. The
  ablations and the unseen cases are the more honest signal.
- Calibration is reported (ECE). Its weights and temperature were not tuned on held-out data.

## Engineering
- **Test isolation:** sandbox tests run in a subprocess with a timeout, not in a container with
  no network access. A malicious patch could reach the network or the filesystem. Mitigation:
  patches come only from the playbook library or the LLM, and the gateway's path allowlist and
  blocklist apply. A production version needs a container per run.
- PRs are local git branches plus markdown artifacts, not GitHub PRs. "Release" copies the patched
  module into a `deployed/` folder that stands in for production.
- Patches are fixed playbook candidates in offline mode. A genuinely new bug cannot be fixed
  offline; it escalates with a report after investigation.
- Single process, SQLite, a global lock in the API: no horizontal scaling, and no concurrent edits
  of the same case.
- Identity comes from an `X-User` header (a role switcher for the demo). There is no
  authentication.
- The follow-up scheduler is manual (`tick`); in production, a cron or worker calls it.
- Duplicate detection uses keyword overlap. Paraphrased duplicates with different vocabulary will be missed.

## Product
- Severity rules are simple keyword and impact heuristics.
- The PRD template is fixed. Option generation offline is grounded in the activity data but
  limited to known levers (pacing, wrap-up, AI assist).
- Conflict detection compares feature/field/polarity triples. A conflict expressed in different
  terms (for example "no PII in exports" against "full phone numbers") needs the LLM tagger to map
  the statement onto the field.
- There are no notification channels beyond the in-app outbox (no email or Slack).

## Offline mode, hybrid mode and learning

Offline mode cannot write a reproducing test or a fix for an issue without a playbook, and its PRD
alternatives come only from a catalogue. Two measures reduce this without a local model:
hybrid mode (the model only for the steps that need one; same eval results as azure mode at about
30% of the cost) and learning (approved model work is reused offline). Live: an export-masking fix
written in hybrid mode ($0.0025) was merged; when the bug was reintroduced and reported in different
words, offline mode reproduced it with the learned test and raised the same fix at $0. Learning only
covers repeats of known defects and similar requests: a new kind of issue still needs the model
(or escalates offline). A learned fix is reused only when its own test fails on the current code,
so a fixed bug or a different file never triggers it. A report matching a case whose fix was
already released is now treated as a possible regression and investigated, not closed as a duplicate.

## Product requirements (features and enhancements)

Evaluated on 8 requests (2 with hand-written templates, 6 without). Before: only the 2 templated
ones produced a usable PRD; the other 6 asked no discovery questions and produced "TBD" with the
request pasted in as the only requirement. Now every request goes through discovery (problem, users,
measurable outcome; weak answers are challenged), grounding by tools (existing capabilities, code
modules, business rules, whether the needed data exists) and a 12-section PRD with acceptance
criteria and a readiness verdict. A missing data source (e.g. no language field for language-based
assignment) blocks readiness. Offline, alternatives and edge cases come from a domain catalogue
(`PRODUCT_DIMENSIONS`), so a request outside it gets only "as requested" and "do nothing"; in Azure
mode one small-model call (~$0.0015) adds alternatives, edge cases and Given/When/Then criteria, each
required to cite a gathered fact. Seen live: the model can still assume things (an "existing
attendance app" that does not exist, a team-B-only scope nobody asked for); the PRD therefore needs
product owner approval before tickets are created. The rubric used (`evals/prd_eval.py`) checks
that each part is present and grounded, not that it is the best product decision.

## Issues without a playbook (investigate, reproduce, fix)

Investigation always runs through the read-only integrations (docs, business rules, code search
and source, logs, database). Reproduction needs a model: offline mode escalates with those findings.
In Azure mode the large model proposes a hypothesis and a reproducing test; it counts only if the
runner sees it fail with an assertion on the current code AND two independent reviews by the small
model (which does not see the proposer's hypothesis) agree that the failure is the reported symptom
and that the test does not demand behaviour a business rule forbids. Live: the seeded export-masking
bug was fixed in 6/6 runs; "the dialer hangs up after 10 seconds" (no such bug exists) escalated in
3/3 runs. Before the review existed, the latter produced a PR that allowed calls at 19:00, against
the compliance window. Residual risk: the reviews are a model judgement; a PR touching
rule-governed code therefore also needs the rule owner's sign-off before merge.

## Request classification (bug / feature / enhancement / config / duplicate)

Probed with 56 phrasings outside the eval set (`tests/test_classification.py` pins the rules found).
On the last set, written after the fixes and run once without tuning: offline 14/16, Azure 15/16.
The remaining miss is a report of a dashboard gap the sandbox data does not show; the agent says the
measured figures disagree and files it as an expectation mismatch rather than a bug. Offline mode
relies on wording cues, so phrasings outside the cue list fall back to asking how to route the
request; in Azure mode one grounded model vote (weak, must quote the request) covers those.
