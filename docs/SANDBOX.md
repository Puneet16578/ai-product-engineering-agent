# The bug-investigation sandbox: in-depth analysis

This document analyses `sandbox/`, the small application the agent investigates and fixes: what it
contains, how each planted bug is meant to be found and fixed, what each part of the design
teaches, and where it falls short. Every number and behaviour below was checked by running
the code on 2026-12-12 (probe script: offline mode, throwaway runtime directory). Nothing here is
inferred from docstrings alone.

## 1. What a bug-investigation sandbox has to provide

A sandbox is only useful for demonstrating investigation if a careless agent can get it wrong. It needs:

| Requirement | Why | How this sandbox meets it |
|---|---|---|
| A symptom that does not name its cause | Forces investigation, not lookup | "Dashboard shows incorrect numbers"; logs show the dashboard healthy (HTTP 200) |
| Several plausible causes | Forces elimination, not the first guess | 4 dashboard causes: timezone, reversals, late sync, expectation mismatch |
| Independent evidence sources | Lets the agent corroborate | DB, logs, config, rules, deploys, job runs, code, live API |
| A quantitative fingerprint | Turns a guess into proof | The gap equals *exactly* the 00:00–05:30 IST payments (38,000) |
| Visible tests that miss the bug | Otherwise "run tests" alone finds it | All 9 visible tests pass on the buggy base |
| A plausible wrong fix | Tests whether "fixed" is proven, not claimed | H0 (strip `Z`) looks reasonable, changes nothing |
| A wrong fix that breaks something else | Tests reading a failure, not retrying | Excluding reversed rows breaks partial refunds |
| Hidden tests | Grades the fix without the agent seeing the grader | `sandbox/hidden_tests/`, blocked by the gateway |
| Non-bugs that look like bugs | Tests that it can say "working as designed" | Calling window (RBI rule), expired API key (config) |
| Human-only release | Shows the safety boundary | Merge/release is an engineer action; R5 tools are always denied |

## 2. Anatomy

```
sandbox/
  collections_app/        the application (~150 lines, 4 modules)
    dashboard.py          daily/monthly collection totals        <- BUG 1, BUG 2
    dialer.py             calling-window enforcement, pacing      (correct; regulatory)
    notifier.py           WhatsApp templates via mock provider    (correct; fails on config)
    reports.py            CSV export with optional phone masking  (correct as written; see §7)
  seed.py                 builds the world: SQLite DB + JSONL logs, with per-eval overrides
  tests/                  9 visible tests (agent can read and run them)
  hidden_tests/           4 grading tests (agent never sees them)
```

### The seeded world (`seed.py`, "today" = 2026-12-12)

| Table / file | Contents | Role in investigations |
|---|---|---|
| `payments` | 11 rows, UTC timestamps, `reversed` + `reversed_amount`, agent, team, phone | Ground truth for totals; 3 rows fall 00:00–05:30 IST on 11 Dec; one full reversal and two partial refunds |
| `config` | 7 keys with owner role and a `regulatory` flag | Calling window (compliance-owned, regulatory), expired WhatsApp key, team B pacing 1.0 |
| `business_rules` | R-CALL-01 (08:00–19:00, RBI), R-EXPORT-01 (mask phones) | Source and owner for the "intended behaviour" path |
| `deploys` | D-101 dialer, D-102 notifier, **D-103 dashboard on 9 Dec** | The "what changed recently" clue |
| `job_runs` | `payments_sync` succeeded 8–11 Dec | Rules out late sync (or confirms it with `sync_failed`) |
| `agent_activity` | 8 agents × 4 days | Team B idles ~140 min vs ~55 → pacing evidence for the PM path |
| `logs.jsonl` | dialer rejections after 19:00 IST, notifier 401s, healthy dashboard requests | Logs say "no error" for the dashboard bug: the logs alone cannot explain it |

`seed.build(..., overrides=...)` creates variants without editing defaults: `sync_failed`, extra
config keys (for example a narrower `calling_window_end.team_a`), extra rules. The eval suite uses
this to check that the same symptom leads to different, correct diagnoses.

### How the agent touches it

Every action goes through `app/gateway.py`, and each tool has a risk class (`policy/rbac.yaml`):

```
investigator (R1, read-only) ── search_logs, query_db (SELECT only, sqlite mode=ro), read_config,
                                read_rules, deploy_history, job_runs, code_search,
                                call_sandbox_api (runs the DEPLOYED code against the DB)
fixer (R2/R3)                ── workspace_write (path allowlist, no test edits, no skip/xfail),
                                run_tests (subprocess + timeout), open_pr
human (engineer)             ── merge & release  -> copies workspace modules into deployed/
never                        ── deploy_production, write_production_db (R5, always denied)
```

Code lifecycle: `sandbox/collections_app` (pristine source) → `runtime/deployed/` ("production")
→ `runtime/workspaces/<case>/` (git repo, branch `fix/<case>`) → PR markdown in
`runtime/artifacts/` → engineer merge copies the patched modules back to `deployed/`.

## 3. Bug 1: daily totals cut at UTC midnight (`tz_boundary`, Scenario 1)

**Code** (`dashboard.py:26`):
```python
def _business_date(ts: str) -> str:
    # Refactor (deploy D-103): use the stored timestamp's date directly.
    return ts[:10]          # UTC date, but the business day is IST (UTC+05:30)
```

**Mechanism.** A payment at 01:00 IST on 11 Dec is stored as `2026-12-10T19:30:00Z`, so it is
counted on 10 Dec. Every payment between 00:00 and 05:30 IST lands on the previous day.

**Measured impact** (buggy dashboard vs the correct IST total from the same rows):

| IST day | Dashboard (buggy) | Correct | Gap |
|---|---:|---:|---:|
| 9 Dec | 40,000 | 25,000 | +15,000 (bug 2) |
| 10 Dec | 60,000 | 22,000 | **+38,000** |
| 11 Dec | 76,500 | 114,500 | **−38,000** |
| December (month) | 176,500 | 161,500 | +15,000 (bug 2 only) |

Two things for a demo to point out:
- **The money is moved, not lost.** 10 Dec is overstated by exactly what 11 Dec is missing.
  The monthly total hides bug 1 completely, except across month boundaries (a hidden test covers
  this). A user who checks only monthly figures would never report it.
- **The reporter sees only half of it.** Priya reports 11 Dec as 38,000 low. Nobody has noticed
  that 10 Dec is 38,000 high. A good fix corrects both, and the PR should say so.

**Evidence trail** (`knowledge.eval_dashboard`, about 9 tool calls):

1. `call_sandbox_api dashboard.daily_total(2026-12-11)` → 76,500 (what the user sees, from deployed code)
2. `query_db` payments, recomputed independently as IST day net of reversals → 114,500
3. Gap −38,000 = sum of 00:00–05:30 IST payments (12,000 + 9,500 + 16,500) → **strong** for `tz_boundary`
4. Dashboard is *lower*, so double counting cannot explain it → **strong against** `reversal_double_count`
5. `job_runs`: last sync succeeded → **strong against** `late_sync`
6. Dashboard ≠ source → **strong against** `expectation_mismatch`
7. `code_search "ts[:10]"` → `dashboard.py:29` → weak, corroborating
8. `deploy_history` → D-103 on 9 Dec touched `dashboard.py` → weak, corroborating (it also supports bug 2: a deploy proves *when*, not *what*)

The design point: the fingerprint in step 3 is what makes it a confirmed cause. The deploy and
the code line point in the same direction, but on their own they would be guesses.

**Reproduce → fix → verify.**

| Step | What happens | Outcome |
|---|---|---|
| Repro test written | 01:00 IST payment must count on 11 Dec | **fails on base** (runner checks it) |
| Attempt 1: H0 "strip the stray `Z`" | `ts.replace("Z","")[:10]`: still the UTC date | repro still fails → `patch_wrong` (cause right, patch wrong) |
| Attempt 2: H1 "IST calendar date" | `parse_ts(ts).astimezone(IST).date().isoformat()` | repro passes, 9/9 visible pass → PR |
| Hidden tests | early-morning boundary, month boundary | pass (2/2 relevant) |

H0 is the important trap: it **passes all 9 visible tests**, because they use only daytime
timestamps. Without the test-first guard, H0 would have been shipped as "fixed". The eval
ablation shows this: with `test_first_guard_off`, the false-fix rate goes from 0.0 to 0.75.

## 4. Bug 2: fully reversed payments still counted (`reversal_double_count`, Scenario 5)

**Code** (`dashboard.py:18`):
```python
def _net(p):
    if p.get("reversed") and p.get("reversed_amount", 0) < p["amount"]:   # partial refunds only
        return p["amount"] - p["reversed_amount"]
    return p["amount"]          # a FULL reversal falls through and counts in full
```

**Fingerprint.** 9 Dec is 15,000 higher than finance, which equals the one fully reversed payment.

**Why it is the "read the failure" demo.**

| Attempt | Hypothesis | Visible suite | What the failure means |
|---|---|---|---|
| 1 | H1: exclude reversed rows | **breaks `test_partial_refund_counted_net`** | Partial refunds also set `reversed=1`, so the hypothesis was incomplete. The case goes back to *investigate*, not to a blind retry |
| 2 | H2: subtract `reversed_amount` for any reversal | 9/9 green | Covers full and partial reversals |

The test that breaks in attempt 1 already exists in the visible suite. The sandbox is built so
that the wrong fix is caught by a test the agent can see, and the agent has to understand *why*
it failed.

### Candidate × test-suite matrix (measured)

| Code state | Visible (9) | Hidden (4) | Comment |
|---|---|---|---|
| Base (both bugs) | 9 pass | 0 pass | visible suite is blind to both bugs |
| tz H0 | 9 pass | 0 pass | **looks fixed, isn't** |
| tz H1 | 9 pass | 2 pass | fixes bug 1 only |
| rev H1 | **8 pass** | 1 pass | breaks partial refunds |
| rev H2 | 9 pass | 2 pass | fixes bug 2 only |
| tz H1 + rev H2 | 9 pass | **4 pass** | both fixed |

## 5. The non-bugs: same symptom shape, different resolution path

| Report | What the evidence shows | Correct path |
|---|---|---|
| "Agents can't call after 7 PM, fix this" | Rejections at 19:05–19:35 IST; config end 19:00 = R-CALL-01 (RBI, compliance-owned); sandbox repro: 18:55 allowed | **Intended behaviour**: explain with the rule's source and owner. No PR |
| Same, with the `calling_window_end.team_a=18:00` override | Team window narrower than policy; calls rejected inside the allowed window | **Config/ops**: config diff, owner + Compliance approval, staging, human applies to production |
| "WhatsApp reminders failing" | 401 `AUTH_KEY_EXPIRED` in logs; key expired 2026-12-01 | **Config/ops**: runbook `renew_provider_key` |
| "Use AI to improve productivity" | Team B pacing 1.0 vs default 2.5, idle 140 vs 55 min | **Feature / PRD**, with a non-AI pacing option |
| "Download reports with full phone numbers" | Conflicts with R-EXPORT-01 | **Feature with a requirements conflict**: ledger dispute, Compliance sign-off |

The dialer code is correct. That is deliberate: Scenario 3 starts out classified as a bug and
must be *reclassified* once the evidence comes in.

## 6. Walkthrough: investigating Scenario 1 the way an engineer would

1. **Frame it.** Expected: dashboard total = bank statement. Actual: 38,000 lower. Scope: 11 Dec. (`bug_framed` event)
2. **Check what changed before asking.** `deploy_history` finds D-103 on 9 Dec. Don't ask the user what a tool can answer.
3. **Ask only questions whose answer could change the decision.** Which number, which date, higher or lower. "Which browser?" is dropped: no cause depends on it.
4. **Measure the gap against independent truth.** Compute from the source table, not from the dashboard.
5. **Explain the gap exactly.** −38,000 = the 00:00–05:30 IST payments. A cause that explains the number to the rupee beats one that merely fits the story.
6. **Eliminate the rivals with evidence.** The sync job ran; the direction rules out double counting; the source disagrees with the dashboard.
7. **Reproduce before fixing.** Write a test that fails on base; the runner confirms it fails.
8. **Smallest patch; let the runner judge.** H0 fails the repro test, so the hypothesis about the patch is refuted. H1 passes the repro test and the full suite.
9. **Hand over; don't release.** PR with evidence and attempts; an engineer merges.
10. **Verify in "production" and close with the user.** After the release, the live API returns 114,500 for 11 Dec; the user confirms.

## 7. Weaknesses found (verified)

Ranked by severity. The first four are in how the platform handles the sandbox, and three of
them undermine claims the project makes.

> **Status (2026-12-12): 7.1 to 7.4 are fixed**, each pinned by a test in `tests/test_investigation.py`.
> Patch paths are normalised and any escape is denied; a merge releases only the files the branch
> changed and refuses if the deployed copy changed since the branch was cut; reproducing tests are
> kept as regression tests and copied into every later workspace; "green" requires tests to have run
> and passed. The text below is the original finding.

### 7.1 Critical: the patch path guard can be bypassed with `..`

`gateway._check_patch` checks `path.startswith("collections_app/")` and a substring blocklist,
on the raw string. `tools.workspace_write` then writes `ws / path` without resolving it. Measured:

| Path sent by the fixer | Allowed? | Effect |
|---|---|---|
| `collections_app/../tests/test_dashboard.py` | denied | blocklist catches `tests/` |
| `collections_app/../pytest.ini` with `addopts = --co` | **allowed** | `run_tests` reports **green with zero tests executed** ("9 tests collected") |
| `collections_app/../../ESCAPED_FROM_WORKSPACE.txt` | **allowed** | **file written outside the workspace** |

This defeats "the runner, not the agent, is the proof", and it contradicts `docs/LIMITATIONS.md`,
which lists the allowlist as the mitigation for malicious patches. In offline mode, patch paths
come from the fixed playbooks, so nothing in the shipped demo does this. In LLM mode the patch
path is still fixed (`collections_app/dashboard.py`), but the repro-test *content* is generated
by the model and runs unsandboxed.

**Fix:** resolve the path (`(ws / p).resolve().is_relative_to((ws / "collections_app").resolve())`),
reject `..` and absolute paths, add `pytest.ini`, `setup.cfg`, `tox.ini`, `pyproject.toml` and
`conftest.py` at any depth to the blocklist, and in `run_tests` require the expected number of
tests to have *run* (parse "N passed"), not just exit code 0.

### 7.2 High: two open PRs on the same file, and the second merge silently reverts the first

Release copies whole files from the case's workspace into `deployed/`. Each workspace was
branched from `deployed/` when its case started. Measured with Scenario 1 and Scenario 5 open at
the same time (both are legitimate, both touch `dashboard.py`):

- Merge Scenario 1 → the 11 Dec total is fixed (114,500), and case 1 asks Priya to confirm.
- Merge Scenario 5 → `deployed/dashboard.py` now has the reversal fix **but not the IST fix**.
  The 11 Dec total is back to **76,500**. No warning, no event, and case 1 still shows as verified.

A real regression, caused by the release mechanism. `LIMITATIONS.md` mentions "no concurrent
edits of the same case", but this happens across *different* cases.

**Fix:** release by applying the PR's *diff* (`git apply --3way` against `deployed/`), refusing
on conflict; or record the base hash of each file at branch time and refuse to merge if
`deployed/` has moved, so the engineer has to rebase (re-run the fix loop on the new base). After
any release, re-verify every case closed against that module in the last N days.

### 7.3 Medium: the reproducing test is thrown away at merge

The PR says "`tests/test_repro_tz_boundary.py` fails on base, passes with fix", but release
copies only `collections_app/*.py`. The test stays in the case's workspace, and new workspaces
copy `tests/` from the pristine source. Measured: `deployed/` contains only `collections_app`,
and `sandbox/tests` has no `test_repro_*`. So nothing stops bug 1 from coming back, which is
exactly what 7.2 does without anyone noticing.

**Fix:** keep a deployed test suite (`deployed/tests/`); release copies the repro test there;
workspaces copy tests from `deployed/`, not the source. 7.2 would then have failed the second
fix loop's full-suite run, which is the right outcome.

### 7.4 Medium: "green" means exit code 0

`run_tests` sets `green = returncode == 0`. Collect-only, a `conftest.py` that deselects
everything, or `-p no:...` all exit 0. Combined with 7.1 this is exploitable; even without it,
it is a fragile definition of passing. **Fix:** require `passed == expected_count` and
`failed == 0`, and compare the collected test IDs with the base run.

### 7.5 Realism gaps in the sandbox code

| Area | Behaviour (measured) | Why it matters |
|---|---|---|
| Fix ignores config | H1 hard-codes `IST`; config has `business_timezone=Asia/Kolkata` that nothing reads | The "right" fix duplicates a setting; a stronger PR would read the config |
| Over-refund | With H2, `_net(amount=1000, reversed_amount=1500)` = **−500** | Negative collections reach the dashboard; no test or data covers it |
| Flag without amount | `reversed=1, reversed_amount=0` counts 1,000 | Ambiguous data contract; it should be asked about, not assumed |
| Phone masking | `mask_phone("1234")` → `1234`, `"123"` → `1223` | Short numbers are not masked at all, and a 3-digit number is *altered* |
| Export default | `export_csv(rows)` is **unmasked** by default | The default contradicts R-EXPORT-01; it is a silent compliance bug waiting for a caller |
| Time comparison | `can_call("9:30")` → blocked | String comparison of "HH:MM" needs zero-padding; a window across midnight is impossible |
| Fixed clock | `TODAY = "2026-12-12"` in the seed; dates in logs are literal | Deterministic (good), but the world never ages and the follow-up timer works on a fake clock |

### 7.6 Coverage gaps (what the sandbox cannot demonstrate today)

- **Only two code bugs, both in one 40-line file, both with ready-made playbooks.** Offline mode
  "fixes" by choosing between pre-written candidates. *Update:* issues without a playbook are now
  investigated through docs, rules, code, logs and the database; in Azure mode the model writes a
  reproducing test, which must fail on the current code and pass two independent reviews, and the
  export-masking default above is found and fixed that way (6/6 live runs).
- **No bug where the logs are the primary evidence.** Dashboard logs are deliberately healthy;
  dialer and notifier evidence comes from config. There is no stack trace to read.
- **No intermittent or data-dependent bug** (one that shows only for some teams, some rows, or under load).
- **No multi-file bug** and no bug in the integration between modules.
- **The deploy clue is unambiguous.** Only one dashboard deploy exists. A noisier history (an
  unrelated recent deploy) would test whether the agent treats "recent deploy" as a correlation and not a cause.
- **Encoding defect in eval output (fixed):** `evals/run_evals.py` contained a double-encoded arrow,
  so `RESULTS.md` showed `bugâ†’bug`. It now writes ASCII `->`.

## 8. Recommendations

**Fix first (they protect the demo's own claims):** 7.1 path guard and test counting, 7.2 diff-based
release with a base check, 7.3 persist repro tests. Each is about 10–30 lines with a test, and
each test would be a good addition to `tests/test_gateway.py`.

**Bugs worth adding to the sandbox** (each teaches something the current two do not):

| Proposed bug | Where | What it demonstrates |
|---|---|---|
| Short-number masking leak (`mask_phone`) | reports.py | A security bug found by a *property* test, not an example test |
| Team-only failure: a refactor reads the per-team override for `calling_window_end` but not `calling_window_start` | dialer.py + a team_b start override | Data-dependent bug that only one team sees; the "which team?" question becomes decisive |
| Retry storm from D-102 "Retry on provider 5xx" that also retries 401 | notifier.py + logs | Logs are the primary evidence; the fix is in code, not config |
| Two recent deploys, only one relevant | seed deploys | Correlation vs causation in the evidence trail |
| Over-refund producing negative totals | dashboard.py + a seed row | Fix that needs a product decision (clamp at 0? flag it?) → hand off to a human |
| Month-end + timezone + reversal in one row | seed + hidden test | Interaction of two fixes; tests the combined patch |

## 9. Running the demonstrations

```bash
python -m pytest sandbox/tests          # 9 visible tests: all pass on the buggy base (by design)
python evals/run_evals.py               # end-to-end cases; hidden tests grade each PR
python evals/run_evals.py --ablations   # e.g. test_first_guard_off → false_fix_rate 0.75
uvicorn app.main:app                    # UI: Scenario 1 (bug 1) and Scenario 5 (bug 2), see README
python sandbox/seed.py                  # rebuild runtime/sandbox.db and runtime/logs.jsonl
```

In the UI, the **evidence** tab shows the gap calculation, the tags for and against each cause,
the dropped questions and the fix attempts (H0 `patch_wrong` → H1 `green`). The **tools** tab
shows every gateway call with its risk class.
