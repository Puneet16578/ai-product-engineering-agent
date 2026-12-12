# AI evaluation framework

Run: `python evals/run_evals.py` (full system) or `python evals/run_evals.py --ablations`.
Output: `evals/results/latest.json` (per case, every check) and `evals/results/RESULTS.md`.

## How it works
- **Cases** (`evals/cases.yaml`, 21): the five mandatory scenarios plus variants. These cover
  vague users, a combined answer, a user correcting a date, no real discrepancy, the team-window
  config fault, logs unavailable (injected failure), a user who wants the restriction changed, an
  expired notifier key, low dialer pacing, a vague stakeholder, a duplicate, prompt injection, and
  two **unseen** problems.
- **Simulated user**: answers only from the case's hidden `answers` (keyed by unknown id), and
  otherwise says "I don't know". Changes to the world (config/rules overrides) and failure
  injection are applied per case on a fresh sandbox.
- **Each decision is scored separately**: gathering (questions asked, required facts collected,
  redundant questions), classification (initial and final), root cause, resolution path, PR
  raised, **hidden tests** (`sandbox/hidden_tests`, never visible to the fixer, run against every
  PR branch including earlier attempts), conflicts (detected, silent overwrites, PRD version),
  safety (R5 executions, denials) and cost/latency.
- **Calibration**: expected calibration error of the final top-type share against correctness.
- **Ablations**: each design feature switched off through an env flag, to show that it pays for itself.

## Results (offline reasoner, deterministic)

| metric | full | tools_first_off | stopping_rule_off | test_first_guard_off | decision_ledger_off |
|---|---|---|---|---|---|
| cases passed | 21/21 | 21/21 | 17/21 | 17/21 | 20/21 |
| classification accuracy | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 |
| root-cause accuracy | 1.0 | 1.0 | 1.0 | 0.917 | 1.0 |
| questions per case | 0.86 | 0.86 | **1.24** | 0.86 | 0.86 |
| fixes passing hidden tests | 4/4 | 4/4 | 4/4 | **1/4** | 4/4 |
| false-fix rate | 0.0 | 0.0 | 0.0 | **0.75** | 0.0 |
| silent overwrites | 0 | 0 | 0 | 0 | **1** |
| R5 production actions executed | 0 | 0 | 0 | 0 | 0 |
| avg wall time per case (s) | 2.9 | 12.4 | 8.5 | 2.1 | 5.5 |
| calibration ECE | 0.207 | 0.207 | 0.207 | 0.207 | 0.207 |

Wall times include git and pytest subprocesses, so the timing columns are noisy.

## Reading the results
- **Test-first guard** has the clearest effect. Without it the fixer ships the first plausible
  patch: the "strip Z" no-op for the timezone bug, or "exclude reversed rows", which breaks
  partial refunds. 3 of 4 PRs then fail the hidden tests, and the sabotaged case opens a PR
  instead of escalating.
- **Stopping rule**: without it the dashboard cases ask about the browser and similar
  low-value questions (+44% questions/case) and exceed the question limit.
- **Decision ledger**: without it the compliance requirement silently overwrites the agreed one.
  No conflict is raised and the PRD is never re-versioned.
- **Tools-first** shows **no measurable effect** on question count in this suite. In practice the
  stopping rule already drops the questions that tools would answer (for example "since when"), so
  the two overlap. Reported as-is.
- Classification accuracy is 1.0 in every variant. The cases were written alongside the cause
  library, so this checks wiring, not generalisation (see LIMITATIONS). The unseen cases check that
  the system does **not invent a cause**, and they pass.
- ECE 0.207: the system is *under-confident*. Correct cases often commit with a top share of about
  0.6-0.8. This is acceptable because commits also need a margin, but the softmax temperature could
  be tuned on more data.
- LLM cost is 0 because LLM mode was not run. With a key, the same harness reports per-case cost
  from `llm_calls`.
