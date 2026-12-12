# Known limitations and unresolved problems

Stated plainly, so reviewers do not have to discover them.

## Reasoning coverage
- **The offline reasoner only knows the sandbox's components** (dashboard, dialer, notifier,
  reports, productivity). Fact extraction uses regex, and causes come from a hand-written library
  with evidence evaluators. A problem about an unseen component (for example payment links) is
  correctly *not* diagnosed: the case escalates or asks for triage instead. It is still not
  handled the way a strong LLM could handle it.
- **LLM mode is implemented but has not been evaluated in this submission.** No API key was
  available while building. `ClaudeLLM` (JSON-schema outputs, consistency re-tagging, cost
  tracing, offline fallback) is wired in. All reported numbers are for offline mode.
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
