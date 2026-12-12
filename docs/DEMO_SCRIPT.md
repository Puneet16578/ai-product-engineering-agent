# Demo video script: the five mandatory scenarios (about 15 minutes)

Every step below was run through the web API in this order on 2026-12-12, with the results shown.
Type the user messages exactly as written: the expected replies depend on them.

## Before recording

1. Start the app (PowerShell, in `D:\NewProject`):
   ```powershell
   $env:AZURE_AI_ENDPOINT = "https://<your-resource>.cognitiveservices.azure.com"
   python -m uvicorn app.main:app --port 8000
   ```
   With an endpoint set, the app runs in hybrid mode. To record with no Azure at all, leave the
   endpoint unset: the scenarios behave the same, apart from the extra model options in Scenarios 2
   and 4.
2. Open http://localhost:8000. Switch **Acting as** (top right) to **Admin**.
3. Reset to a clean state, so the case list is empty:
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/admin/reset -Headers @{"X-User"="admin"}
   ```
4. Keep a second window open on `docs/ARCHITECTURE.md` (diagrams) and `evals/results/RESULTS.md`.

**How the agent talks:** the chat uses plain language for the person who raised the request (no
scores, tool names or test names). The technical detail behind every message is in the tabs below,
so point at the chat for "what the user sees" and at the tabs for "how it decided".

**Where to point in the UI:**
- **Chat:** the conversation.
- **Evidence:** facts with sources, evidence tags, scores, classification history and dropped questions.
- **Timeline:** every stage transition.
- **Tools:** every tool call with its risk class.
- **PRD:** the requirements document, ledger and tickets.
- **Approvals** (left panel): the human decisions waiting.

---

## 0. Introduction (1 min)

**Show:** the system overview diagram in `docs/ARCHITECTURE.md`.

**Say:**
> "Every request becomes a case. The AI gathers evidence and proposes; code and policy decide when
> a case can move forward, and people approve anything that touches production. All tools go
> through a gateway with risk levels; production writes are always denied to the agent. Nothing is
> overwritten: there is an append-only event log."

---

## Scenario 1: Ambiguous bug (3 min)

**Requirement:** investigate, gather evidence, determine the next action.

| Step | Acting as | Do |
|---|---|---|
| 1 | Priya | Submit: `The collection dashboard is showing incorrect numbers.` |
| 2 | | **Point out:** before asking anything, it already checked deploy history and found deploy D-103 to the dashboard on 9 Dec. It asks only what tools cannot answer: which number and which date. |
| 3 | Priya | Reply: `Yesterday's daily total.` |
| 4 | | **Point out:** it records date = 2026-12-11 and asks the one remaining question: higher or lower, by how much, compared with what. |
| 5 | Priya | Reply: `About 38,000 lower than the bank statement.` |
| 6 | | **Evidence tab:** <br>• the API total compared with a direct read-only DB query; <br>• code reading shows the day is cut at UTC midnight; <br>• the sync job ran fine (so that cause is weakened). <br>Three competing causes are scored; `tz_boundary` is confirmed. |
| 7 | | **Fix attempts:** hypothesis H0 failed its reproducing test (`patch_wrong`), H1 went green. The test failed on the old code and passes with the fix; the full suite is green. A PR is waiting for engineer review. |
| 8 | Dev | Click **Merge & release PR**. |
| 9 | | **Point out:** it re-checks the original complaint: the 11 Dec total is now ₹114,500, matching the payment records, and it asks Priya whether it matches her bank statement. |
| 10 | Priya | Reply: `Yes, it matches the bank statement now.` The case closes. |

**Say:**
> "It turned a vague complaint into a precise bug statement, used tools before asking questions,
> compared competing causes with evidence, proved the bug with a failing test, and closed only after
> the requester confirmed the original problem was solved."

---

## Scenario 2: Ambiguous requirement (3 min)

**Requirement:** turn the request into an actionable requirement without unsupported assumptions.

| Step | Acting as | Do |
|---|---|---|
| 1 | Meera | Submit: `We need AI to improve agent productivity.` |
| 2 | | **Point out:** it records "use AI" as a *proposed solution*, not as the requirement (PRD tab, ledger). Before asking, it pulled agent activity data: team B is idle 29% of the shift, team A spends 31% on wrap-up. It found an open case "Dialer very slow for team B". Then it asks *which problem* to solve. |
| 3 | Meera | Reply: `We just want to use AI.` |
| 4 | | **Point out:** it pushes back: "That restates the solution. What goes wrong today that it should fix?" A vague answer is not written into the requirements. |
| 5 | Meera | Reply: `Team B agents sit idle between calls, so fewer customers are reached each day and overdue amounts grow.` |
| 6 | | It asks for the success measure and target. |
| 7 | Meera | Reply: `Calls per agent per hour from 9 to 11 by end of Q1.` |
| 8 | | **PRD tab:** <br>• problem; users; the challenge to "use AI"; <br>• metric with baseline 9, target 11, by end of Q1 (parsed from her words); <br>• options including a **non-AI option**, with "Do nothing" last; <br>• requirements with acceptance criteria; edge cases; open questions; <br>• a labelled assumption ("Assumes wrap-up time is mostly note-taking - not confirmed"); <br>• the wrap-up target shown as "(suggested -30%; to agree with ops)", not as agreed. |
| 9 | | **Key point:** the recommendation is **O2, fix the dialer pacing for team B**, which needs no AI, because the stated problem is idle time. In hybrid mode the model adds 3 more options, each labelled "(model)" and required to cite evidence. |
| 10 | Arjun (product owner) | **Approvals → Approve.** Tickets are created and linked to requirement IDs. (If Priya tries, the approval is refused: wrong role.) |

**Say:**
> "It challenged the solution, grounded the discussion in real activity data, refused a vague
> answer, and recommended the cheapest fix for the actual problem, which here is not AI.
> Everything it assumed is labelled, and a product owner approves before any work starts."

---

## Scenario 3: Incorrect initial classification (2 min)

**Requirement:** work out whether it is a bug, a compliance restriction or a configuration issue.

| Step | Acting as | Do |
|---|---|---|
| 1 | Rahul | Submit: `The system is not allowing agents to call customers after 7 PM. Please fix this.` |
| 2 | | **Point out:** the first read is **Bug** ("not allowing", "fix"), but it says it isn't sure yet and names the possibilities (legal calling hours, the team's setting), so it investigates instead of acting. The confidence score (0.47) is in the Evidence tab. |
| 3 | | **Evidence:** it read the config (window ends 19:00) and the business rules: R-CALL-01 "Recovery calls only between 08:00 and 19:00", source the RBI Fair Practices Code, owner Compliance. Classification changes **Bug → Configuration/operational** (Evidence tab, history). Timeline: investigate → classify → investigate → explain. |
| 4 | | It explains this is working as designed, **no PR**, and offers to open an enhancement with Compliance as approver if a change is still wanted. |
| 5 | Rahul | Reply: `Yes, that makes sense, thanks.` The case closes. |

**Optional variant (configuration fault):** the eval case `s3_team_window_config` sets team A's
window to 18:00 while policy allows 19:00. The agent then proposes the config change 18:00 → 19:00
and requires team lead **and** compliance approval. Show it in `evals/results/RESULTS.md`, or say it.

**Say:**
> "The words said 'bug', the evidence said 'regulation'. It changed its classification based on
> evidence, explained why, and did not write a code fix for something that is not broken."

---

## Scenario 4: Conflicting information (2.5 min)

**Requirement:** handle contradictory requirements without silently overwriting agreed ones.

| Step | Acting as | Do |
|---|---|---|
| 1 | Ops head | Submit: `We need an option to download reports with full customer phone numbers.` |
| 2 | | **Point out:** it found the existing CSV export and rule R-EXPORT-01 (mask phone numbers unless authorised), and recorded the request as a proposed solution. |
| 3 | Ops head | Reply: `Daily payments report used by ops leads to call back customers.` A PRD is drafted. |
| 4 | Arjun | **Approve** the PRD. Ledger: D-6 "Export includes full customer phone numbers" is **Agreed**; tickets are created. |
| 5 | Kavya (compliance) | PRD tab → **Add requirement**: `Exports must mask customer phone numbers.` |
| 6 | | **Point out:** <br>• a **conflict banner** appears; <br>• D-6 becomes **Disputed** and the new statement D-7 is **Proposed**; <br>• the dependent ticket goes **on hold**; <br>• both sides are shown with options. <br>The AI does **not** pick a winner. |
| 7 | Arjun | Approvals → **Compromise (opt 1)**. |
| 8 | Kavya | Approvals → **Compromise (opt 1)**. Both required roles have now decided. |
| 9 | | **Ledger:** D-8 "Mask by default; full numbers only for authorised roles, access logged" is **Agreed**. D-6 and D-7 are **Superseded** with a link to D-8. Nothing is deleted. PRD becomes **v2**. <br>Switch back to Ops head: the chat explains the conflict and the outcome in plain words. |

**Say:**
> "The agreed requirement was never overwritten. It was marked disputed, work that depended on it
> was paused, and the people who own the decision resolved it. The full history stays in the ledger."

---

## Scenario 5: Failed autonomous resolution (3 min)

**Requirement:** a proposed fix fails its tests; the platform recovers, revisits its assumptions,
and escalates when necessary.

1. Force every patch to fail, so the escalation is visible:
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/admin/inject -Headers @{"X-User"="admin"} -ContentType "application/json" -Body '{"tool":"fixer","mode":"sabotage"}'
   ```

| Step | Acting as | Do |
|---|---|---|
| 2 | Priya | Submit: `Collection dashboard total for 9 Dec is wrong.` |
| 3 | Priya | Reply: `It is higher than the finance report by 15,000; reversed payments seem included.` |
| 4 | | **Point out:** <br>• the gap of +15,000 exactly equals the fully reversed payments on 9 Dec (DB query): cause `reversal_double_count` is confirmed; <br>• all fix attempts fail (patch_wrong, patch_wrong, then no candidates left); <br>• **it escalates instead of guessing**, with a message saying exactly what it knows; <br>• the escalation report (`runtime/artifacts/ESC-*.md`) holds what the requester said, the bug statement, ranked hypotheses with evidence for and against, the fix attempts and failing tests. |

5. Remove the injected failure:
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/admin/inject -Headers @{"X-User"="admin"} -ContentType "application/json" -Body '{"tool":"fixer","mode":null}'
   ```

| Step | Acting as | Do |
|---|---|---|
| 6 | Dev | Click **Extend budget & retry**. |
| 7 | | **Point out the recovery:** <br>• attempt 1, "reversed rows should be excluded", **breaks an existing test** (`test_partial_refund_counted_net`); <br>• it tells Priya in plain words: "My first fix didn't work … I'm going back to look again rather than just trying another quick fix"; <br>• it records why ("partial refunds also use the reversed flag; the reversal hypothesis was incomplete") and the case goes **back to investigate** (Timeline: fix → investigate → fix); <br>• attempt 2, "subtract the reversed amount", is green, and a PR waits for review. |

**Say:**
> "A failing test is treated as evidence about the hypothesis, not as noise. When the test broke, the
> agent went back to investigation and found a better fix. When it could not succeed, it stopped
> within its budget and handed over a complete report; a human decided to give it more budget."

---

## Close (1 min)

- **Tools tab:** every call with its risk class. Production writes (R5) are never executed.
- **`evals/results/RESULTS.md`:**
  - 21/21 cases pass;
  - ablations: without the test-first check, 3 of 4 fixes are wrong; without the stopping rule, about
    40% more questions; without the ledger, 1 silent overwrite.
- **Cost:** this whole demo used about $0.002 of model credit in hybrid mode.
- **Limitations:** `docs/LIMITATIONS.md`, for example no real login and no container isolation for tests.
