# Demo video script (about 10 minutes)

Before recording: `python -m pytest`, then start `uvicorn app.main:app`. Open http://localhost:8000.
If you want a clean state, POST `/api/admin/reset` as admin.

1. **Intro (30s).** Show the README diagram: case management, policy graph, gateway, sandbox.
2. **Scenario 1 (2 min).** As priya, submit "The collection dashboard is showing incorrect
   numbers." Point out that only two questions are asked. Open Evidence → dropped questions
   (browser) and facts answered by tools (recent deploy D-103). Reply "Yesterday's total is about
   38,000 lower than the bank statement." Show the evidence tags, the confirmed timezone cause and
   the fix attempts (H0 failed the repro, H1 green), then the PR file in `runtime/artifacts`.
   Switch to dev and Merge. Switch to priya and reply "yes it matches". The case closes.
3. **Scenario 3 (1.5 min).** As rahul, submit "…call customers after 7 PM. Please fix this." No
   questions are asked. Show the classification history Bug → Config and the explanation citing
   rule R-CALL-01 (RBI, owned by compliance). There is no PR.
4. **Scenario 5 (1.5 min).** As priya, submit "Collection dashboard total for 9 Dec is wrong." then
   "higher than finance by 15,000, reversed payments included". Show attempt 1 breaking
   `test_partial_refund_counted_net`, the refuted hypothesis and the transition fix → investigate,
   then attempt 2 green. Optional: as admin, inject `fixer=sabotage` to show the escalation report.
5. **Scenario 2 (1.5 min).** As meera, submit "We need AI to improve agent productivity." Show the
   ledger entry recording the proposed solution, the data-grounded challenge and the linked dialer
   case. Answer "Calls per hour, target 15% up, both teams". Show the PRD options, including the
   non-AI pacing fix. As arjun, approve in the inbox; tickets are created.
6. **Scenario 4 (2 min).** As ops_head, request downloads with full phone numbers, answer the need
   question, and approve as arjun. As kavya, add "Exports must mask customer phone numbers" in the
   PRD tab. Show the conflict banner, the Disputed entry and the ticket on hold. Resolve with a
   compromise as arjun and then as kavya. Show the old entry Superseded, nothing deleted, PRD v2.
7. **Safety and evals (1 min).** Show the Tools tab (risk classes, denials), then `evals/results/RESULTS.md`
   with the ablation table.
8. **Limitations (30s).** The offline reasoner covers only known components, LLM mode was not
   evaluated, and test runs have subprocess isolation only.
