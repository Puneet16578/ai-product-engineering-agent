# Autonomous AI Product & Engineering Agent

A case-management platform with an AI driving each case. A user describes a problem in plain
language ("the collection dashboard is showing incorrect numbers"). The platform gathers context
(tools first, then targeted questions), classifies the request with a scored and explained
decision that it can revise, and follows the right path to closure:

- **Bug**: investigate with read-only tools, reproduce with a failing test, fix in a sandbox
  branch, run the full test suite, open a PR for human review, and verify after release. If the
  fix loop fails, it escalates with a full report.
- **Configuration / ops issue**: prepare the exact config diff, get approval from the owner
  (and Compliance for regulatory keys), apply it in staging, then verify after a human applies it
  in production.
- **Intended behaviour** (for example the regulatory calling window): explain it with the rule's
  source and owner, or spawn an enhancement request.
- **Feature / enhancement**: a PM agent grounds the request in data, challenges the proposed
  solution, drafts a PRD on top of an append-only decision ledger, gets approval, and creates tickets.
- **Duplicate / regression**: link to the parent case, or reopen the investigation.

Follow-ups, reminders, escalations, reopening and an auditable event log run around all of these paths.

<p align="center">
  <a href="https://ai-engineering-agent-demo.streamlit.app/"><img alt="Live demo" src="https://img.shields.io/badge/Live%20demo-Streamlit-FF4B4B?logo=streamlit&logoColor=white"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white">
  <img alt="Tests" src="https://img.shields.io/badge/tests-143%20passing-2EA44F">
  <img alt="Evals" src="https://img.shields.io/badge/evals-21%2F21%20%C2%B7%20PRD%2064%2F64-2EA44F">
  <img alt="LLM" src="https://img.shields.io/badge/LLM-offline%20%7C%20hybrid%20%7C%20Azure%20%7C%20Claude-6F42C1">
</p>

## Architecture at a glance

```mermaid
flowchart LR
    %% ───────────── People ─────────────
    subgraph USERS["👥 People & roles (RBAC)"]
        direction TB
        REQ["🙋 Requesters<br/>Ops · Team leads"]
        PO["🧭 Product owner"]
        ENG["🛠️ Engineers"]
        CMP["⚖️ Compliance"]
    end

    %% ───────────── Front ends ─────────────
    subgraph FRONT["🖥️ Front ends"]
        direction TB
        UI["Web UI<br/>chat · evidence · timeline · PRD"]
        ST["Streamlit demo<br/>5 one-click scenarios"]
        API["FastAPI<br/>23 REST endpoints"]
    end

    %% ───────────── Brain ─────────────
    subgraph CORE["🧠 Orchestrator · app/platform.py"]
        direction TB
        SUP{{"Supervisor loop<br/>stage graph from workflow.yaml"}}
        INTAKE["💬 Intake agent<br/>tools first, then 1 question at a time"]
        CLS["🏷️ Classifier<br/>scored · explained · revisable"]
        INV["🔎 Investigator<br/>logs · data · deploys · code"]
        FIX["🧪 Fixer<br/>failing test → patch → full suite"]
        PM["📄 PM agent<br/>challenge solution → grounded PRD"]
        FU["🔁 Follow-up<br/>verify · reopen · close"]
        VOICE["🗣️ Voice<br/>plain-language replies"]
    end

    %% ───────────── Guard rails ─────────────
    subgraph GUARD["🛡️ Guard rails"]
        direction TB
        POL["Policy engine<br/>guards · budgets · transitions"]
        GW["Tool gateway<br/>risk classes R0–R5<br/>R5 production = always denied"]
        LEDGER["Append-only decision ledger<br/>conflicts never overwritten"]
    end

    %% ───────────── Models ─────────────
    subgraph MODELS["🤖 Model layer · app/llm.py"]
        direction TB
        OFF["Offline reasoner<br/>$0 · deterministic"]
        HYB["Hybrid<br/>offline facts + model reasoning"]
        AZ["Azure AI Foundry<br/>gpt-4.1-mini · gpt-oss-120b"]
        CL["Anthropic Claude"]
    end

    %% ───────────── World ─────────────
    subgraph WORLD["🏦 Sandbox collections app"]
        direction TB
        LOGS[("Logs · job runs<br/>deploy history")]
        DB[("Read-only DB<br/>seed data")]
        CODE["Source + git workspaces<br/>dashboard · dialer · reports"]
        TESTS["pytest<br/>visible + hidden tests"]
    end

    %% ───────────── Memory ─────────────
    subgraph STORE["💾 Memory · SQLite"]
        direction TB
        EVT[("Cases · events<br/>tamper-proof triggers")]
        KN[("Knowledge<br/>learned fixes · learned PRDs")]
        AUD[("Tool & LLM call audit<br/>cost budget")]
    end

    REQ & PO & ENG & CMP --> UI & ST
    UI --> API --> SUP
    ST --> SUP
    SUP --> INTAKE --> CLS
    CLS -->|bug / config / rule| INV
    CLS -->|feature / enhancement| PM
    INV -->|confirmed cause| FIX
    FIX -->|PR for human review| FU
    PM -->|approved PRD → tickets| FU
    INTAKE & INV & FIX & PM & FU -.-> VOICE
    SUP <--> POL
    INV & FIX --> GW
    PM --> LEDGER
    GW --> LOGS & DB & CODE & TESTS
    CLS & INV & FIX & PM -.-> MODELS
    SUP --> EVT
    FIX & PM -->|learn on merge / approval| KN
    KN -->|reuse offline, $0| INV
    GW --> AUD

    classDef people fill:#1f6feb,stroke:#58a6ff,color:#fff
    classDef front fill:#8250df,stroke:#d2a8ff,color:#fff
    classDef core fill:#0d1117,stroke:#3fb950,color:#e6edf3,stroke-width:2px
    classDef guard fill:#9a3412,stroke:#fb923c,color:#fff
    classDef model fill:#6f42c1,stroke:#c297ff,color:#fff
    classDef world fill:#0e7490,stroke:#67e8f9,color:#fff
    classDef store fill:#374151,stroke:#9ca3af,color:#fff
    class REQ,PO,ENG,CMP people
    class UI,ST,API front
    class SUP,INTAKE,CLS,INV,FIX,PM,FU,VOICE core
    class POL,GW,LEDGER guard
    class OFF,HYB,AZ,CL model
    class LOGS,DB,CODE,TESTS world
    class EVT,KN,AUD store
```

### Case lifecycle: every request is a state machine

```mermaid
stateDiagram-v2
    direction LR
    [*] --> intake: user describes problem
    intake --> classify: gathering complete
    classify --> duplicate: same open / released issue
    classify --> investigate: needs evidence
    classify --> prd: feature or enhancement
    investigate --> classify: evidence says different type
    investigate --> fix: confirmed bug cause
    investigate --> config_change: confirmed config issue
    investigate --> explain: intended behaviour (e.g. 7 PM rule)
    investigate --> escalated: budget exhausted
    escalated --> investigate: engineer extends budget
    fix --> investigate: fix contradicts cause
    fix --> open_pr: repro fails on base, suite green
    open_pr --> follow_up: human merges & releases
    config_change --> follow_up: owner (+ compliance) approves
    explain --> follow_up
    prd --> ticketing: product owner approves
    ticketing --> follow_up
    duplicate --> investigate: regression
    follow_up --> investigate: "still broken" (reopen)
    follow_up --> closed: requester confirms
    closed --> [*]
```

### Bug path: proven with a failing test before any fix

```mermaid
sequenceDiagram
    autonumber
    actor U as 🙋 Requester
    participant A as 🧠 Agent
    participant G as 🛡️ Tool gateway
    participant S as 🏦 Sandbox
    actor E as 🛠️ Engineer
    U->>A: "The collection dashboard is showing incorrect numbers."
    A->>G: deploy history, logs (before asking anything)
    G-->>A: dashboard changed 9 Dec (D-103)
    A->>U: Which number, which date? Higher or lower, by how much?
    U->>A: Yesterday's daily total, ~38,000 lower than the bank
    A->>G: read-only SQL + code search
    G->>S: query payments around midnight
    S-->>A: payments after 18:30 UTC missing → cause: tz_boundary
    A->>S: write failing test (must FAIL on current code)
    A->>S: patch in isolated git branch → full test suite green
    A->>E: Pull request with evidence & test
    E->>A: Merge & release
    A->>U: "Does it match the bank statement now?"
    U->>A: Yes ✅ → case closed, fix learned for next time
```

### What the evaluation shows

| Metric | Result |
|---|---|
| Classification accuracy (21 scripted cases) | **100 %** |
| Root-cause accuracy | **100 %** |
| Fixes passing hidden tests | **4 / 4**, false-fix rate **0 %** |
| Questions asked per case | **1.0** (tools first, then ask) |
| Silent overwrites of agreed requirements | **0** |
| Production actions executed by the agent | **0** (R5 always denied) |
| Hybrid mode cost per eval case | **≈ $0.00015** |

Ablations in [evals/results/RESULTS.md](evals/results/RESULTS.md) show what breaks when each guard rail is removed
(for example, turning off the test-first guard makes **75 %** of fixes false).
Full design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

> Design document: *Autonomous AI Product & Engineering Agent: architecture and workflow*
> (Puneet Gupta). This repository implements that design. Where it deviates, the reason is in
> [docs/DECISION_LOG.md](docs/DECISION_LOG.md).

## Live demo (Streamlit)

**Try it: https://ai-engineering-agent-demo.streamlit.app/**

`streamlit_app.py` is a Streamlit front end for the same agent, made for hosting on Streamlit
Community Cloud: `streamlit run streamlit_app.py`. It runs the offline reasoner (no API keys, no
model cost), gives each visitor a private fresh sandbox, and has the five demo scenarios one click
away in the sidebar, with the exact replies to type. `packages.txt` installs git, which the fixer
uses for its workspaces.

## Quick start

```bash
pip install -r requirements.txt
python -m pytest                      # 143 platform + sandbox tests
python evals/run_evals.py             # AI evaluation suite -> evals/results/RESULTS.md
python evals/run_evals.py --ablations # + feature switch-off comparison
uvicorn app.main:app --reload         # UI at http://localhost:8000
```

Or with Docker: `docker compose up --build`, then open http://localhost:8000.

**LLM mode.** By default the platform runs a deterministic offline reasoner, so it needs no key
and every test and eval run is reproducible and free. To use Claude for fact extraction, evidence
tagging (with a 3-run consistency check), question phrasing and patch proposals:

```bash
ant auth login            # or: export ANTHROPIC_API_KEY=...
export LLM_MODE=anthropic # MODEL_LARGE=claude-opus-5-5, MODEL_SMALL=claude-haiku-5-5 by default
```

**Azure AI Foundry** (no API key: signs in with your `az login` session; your account needs the
*Cognitive Services OpenAI User* role on the resource):

```bash
az login
export AZURE_AI_ENDPOINT=https://<your-resource>.cognitiveservices.azure.com
export LLM_BUDGET_USD=2.0   # hard cap on estimated spend; past it the offline reasoner answers
# deployment names: MODEL_SMALL=gpt-4.1-mini (extraction, tagging), MODEL_LARGE=gpt-oss-120b (patches)
```

With an endpoint set, the default is **hybrid mode** (`LLM_MODE=hybrid`): fact extraction, routing,
question wording and evidence weighing run offline for free, and the Azure model is called only to
write a reproducing test, propose a fix, review a reproduction and suggest PRD alternatives.
`LLM_MODE=azure` uses the model for every step.

| 21-case eval suite | passed | estimated cost | time per case |
|---|---|---|---|
| offline | 21/21 | $0 | ~2.4 s |
| hybrid (default with an endpoint) | 21/21 | ~$0.003 | ~4.2 s |
| azure | 21/21 | ~$0.011 | ~8.9 s |

Other cost controls: per-task output caps, a hard budget, LLM-extracted facts accepted only if
grounded in the user's words.

**Offline mode learns.** When an engineer merges a fix the model wrote, the reproducing test, patch
and symptom are stored as a *learned fix*. If a similar report arrives later (offline or hybrid),
the learned test is run first: only if it fails on the current code (the same defect is present)
is the learned patch reused, at no model cost, and it still goes through the full test suite and
PR review. Alternatives and edge cases from an approved PRD are reused the same way for similar
requests.

If an LLM call fails, the platform falls back to the offline reasoner and logs the fallback.

## Demo walkthrough (UI)

Switch users with the "Acting as" selector (roles come from `policy/rbac.yaml`).

| # | As | Do | What to look at |
|---|---|---|---|
| 1 | priya | "The collection dashboard is showing incorrect numbers." then "Yesterday's total is about 38,000 lower than the bank statement." | Tools checked before asking; browser question dropped; evidence tab (gap = 00:00-05:30 IST payments); fix attempt 1 (H0) fails the repro test, attempt 2 is green; PR in `runtime/artifacts`. As **dev**: Merge & release. As priya: "yes it matches". Case closes. |
| 2 | meera | "We need AI to improve agent productivity." | "Use AI" recorded as a proposed solution; activity data pulled before asking; linked dialer case; PRD options include a non-AI pacing fix. As **arjun**: approve in inbox, tickets are created. |
| 3 | rahul | "The system is not allowing agents to call customers after 7 PM. Please fix this." | No questions; starts as Bug, reclassified to Config/ops after logs + config + rules show RBI calling window; explained, no PR. |
| 4 | ops_head | "We need an option to download reports with full customer phone numbers." | After approval, as **kavya** add the requirement "Exports must mask customer phone numbers" (PRD tab): D-x becomes Disputed, conflict banner shows, ticket goes on hold, conflict approval needs product owner + compliance. Resolve: old entry Superseded (never deleted), PRD v2. |
| 5 | priya | "Collection dashboard total for 9 Dec is wrong." then "higher than finance by 15,000, reversed payments included" | Attempt 1 (exclude reversed rows) breaks `test_partial_refund_counted_net`, so the case goes back to investigate and attempt 2 subtracts the reversed amount. As **admin**, inject `fixer=sabotage` (API) to see budget exhaustion and the escalation report. |

The failure-injection API is `POST /api/admin/inject {"tool":"search_logs","mode":"error"}` (as admin). The case
then records "evidence unavailable" and escalates; it does not invent a cause.

## Repository layout

```
app/            platform: orchestrator (platform.py), gateway, policy+guards, classifier,
                knowledge (causes, evaluators, unknowns, playbooks), LLM adapters, API, UI
policy/         workflow.yaml (stages, transitions, guards, budgets, approvals), rbac.yaml
sandbox/        collections app with seeded bugs, seed data/logs, visible + hidden tests
evals/          cases.yaml, run_evals.py, results/
tests/          policy, gateway/safety, end-to-end scenario tests
docs/           ARCHITECTURE, DECISION_LOG, EVALUATION, LIMITATIONS, DEMO_SCRIPT
```

## Documentation

- [Architecture and design](docs/ARCHITECTURE.md)
- [Decision log](docs/DECISION_LOG.md) (considered, rejected and implemented)
- [Evaluation](docs/EVALUATION.md) and [results](evals/results/RESULTS.md)
- [Bug-investigation sandbox: in-depth analysis](docs/SANDBOX.md) (seeded bugs, evidence trails, verified weaknesses)
- [Known limitations and unresolved problems](docs/LIMITATIONS.md)
- [Demo video script](docs/DEMO_SCRIPT.md)
