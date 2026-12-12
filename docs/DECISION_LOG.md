# Decision log

Each entry records what was chosen, what was rejected and why. Entries 1-17 come from the design
document. Entries 18 onwards were made during the build, mostly to fit the timeline, and are
listed with their production upgrade path.

| # | Decision | Rejected options | Reason |
|---|---|---|---|
| 1 | State-graph supervisor + specialist agents | Single ReAct agent; fixed pipeline; agent swarm | Dynamic inside stages, controlled at the edges; resumable; each decision testable |
| 2 | Case file with sourced facts as the core data model | Chat history as memory | Explainable decisions, no repeated questions, small prompts |
| 3 | Hypothesis-driven questioning with a buildable value-of-question check | Questionnaires; free chat | A question whose predicted answers cannot change the path is not asked; measurable |
| 4 | Failing test required before any PR (runner-verified both ways) | Patch from code reading | Proof the bug is understood. The ablation shows a false fix without it |
| 5 | Read-only investigation; sandbox-only writes; no prod changes | Write access for experiments | Safety; the brief's rule on production |
| 6 | Decision ledger with generated PRD | LLM rewrites a free-text PRD | No silent loss; explicit conflicts; approvals bound to a version |
| 7 | Business rules and config as structured data | Rules only in docs | Exact, sourced answers for compliance questions (Scenario 3) |
| 9 | Model routing by step (small model for extraction, large for tagging/patches) | One model for everything | Cost and latency; tiers set in env/config |
| 10 | Feedback as examples/eval cases, no fine-tuning | Fine-tuning | Cheap, inspectable, works with little data |
| 11 | Type and relation as two separate labels | Duplicate as a fifth class | A duplicate is always also some type; regression handling follows |
| 12 | Class and cause hypotheses kept apart; causes imply types | One mixed list | "Late sync" is a cause, never a class |
| 13 | Confidence computed by code from tagged evidence; 3-run consistency check in LLM mode | Model-stated probability | Calibratable and auditable |
| 14 | Workflow declared in a policy file, validated at startup | Graph wired in code | Live workflow changes are config edits plus a test (`test_live_change_add_security_review_stage_is_a_config_edit`) |
| 15 | Separate config-change stage with owner lookup and Compliance for regulatory keys | Config as a side branch | Many complaints are config/ops and need diffs and approvals, not PRs |
| 16 | Severity triage at intake | Same flow for every case | P0/P1 notify the owning engineer immediately |
| 17 | Hard guards against bending tests in the gateway and runner | Budgets/prompts only | Budgets limit attempts but do not stop a bad patch |
| 18 | **SQLite** (Postgres-portable schema) instead of Postgres + pgvector | Postgres from day one | One file and zero setup for reviewers. Triggers give the same append-only guarantee. Upgrade: swap `Store` to psycopg and add pgvector for knowledge search |
| 19 | **Own small graph runner** (`_run`/`_advance` over the YAML) instead of LangGraph | LangGraph | The graph is about 60 lines, checkpoints are explicit (`save_case` after every step), and pause-for-human is a `pending` field. Fewer moving parts to explain live. LangGraph remains a drop-in option |
| 20 | **Deterministic offline reasoner as the default**, Claude as an opt-in | LLM-only | Reproducible tests and evals at zero cost, a CI gate without API keys, and graceful degradation when the provider is down. The trade-off: offline extraction is regex-based and its cause library covers only the known components (see LIMITATIONS) |
| 21 | Knowledge search by keyword overlap | Embeddings | Fine at this data size; avoids an embedding dependency. Two-step duplicate check (similarity, then concrete signals such as same date) limits false matches |
| 22 | PRs as local git branches + markdown PR artifacts | GitHub API | Works offline and needs no token. The `open_pr` tool is the single adapter point for GitHub |
| 23 | Tests run in a subprocess with a timeout | Docker container per run | Docker-in-Docker adds setup cost for reviewers. Isolation is weaker (no network sandbox); see LIMITATIONS |
| 24 | Follow-up timer as an explicit `tick` endpoint | Redis + arq worker + scheduler | Deterministic and demoable ("+24h"). In production, a scheduler calls `tick` |
| 25 | The cause library includes a plausible-but-wrong first candidate for the timezone fix (H0) | Only correct playbooks | Exercises the "patch wrong vs cause wrong" logic and makes the test-first ablation meaningful |
| 26 | Requirements are extracted only from stakeholder statements, never from retrieved docs | Mixing all context | Bug found in testing: a masking rule in the docs flipped the requester's own requirement |
| 27 | Unseen components → escalate/triage rather than guess | Generic LLM guessing offline | "Never invent results." Unseen cases are in the eval set and must not produce a cause |
