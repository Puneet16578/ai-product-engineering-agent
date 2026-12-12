"""Product-requirement evaluation: 8 feature/enhancement requests, a stakeholder who answers the question
actually asked, and a presence-and-grounding rubric for the 8 required capabilities.

Usage: python evals/prd_eval.py . [request ids] [--weak] [-v] [-m]   (LLM_MODE=azure to include the model)
"""
import os, sys, tempfile, json, re
from pathlib import Path
sys.path.insert(0, sys.argv[1]); os.environ.setdefault("LLM_MODE", "offline")
from app.config import Settings
from app.platform import Platform

KINDS = [("route", r"used to work"), ("problem", r"what problem would this solve"), ("users", r"who would use it"),
         ("outcome", r"how will we know it worked"), ("metric", r"which outcome matters"), ("scope", r"which teams are in scope"),
         ("report", r"which report do you need")]
R = {
 "ai_productivity": ("meera", "We need AI to improve agent productivity.",
     {"metric": "Calls per hour matters most; target 15% up.", "scope": "Both teams, by end of Q1, no extra budget."}),
 "download_reports": ("ops_head", "We need an option to download reports.",
     {"report": "Daily payments report for ops leads to reconcile with finance each morning; include customer phone."}),
 "mobile_app": ("ops_head", "Can we get a mobile app for field agents?",
     {"route": "We don't have this today.", "problem": "Field agents log visits on paper and we see the data 2 days late, so follow-ups are missed.",
      "users": "40 field agents in Pune and Nagpur, and their 4 team leads.", "outcome": "Visit data available same day; missed follow-ups down from 30% to 10% within 3 months."}),
 "leaderboard": ("ops_head", "We'd love a leaderboard so agents can see who collected the most this week.",
     {"route": "We don't have anything like it.", "problem": "Motivation is low in team B and their collections dropped 20% this quarter.",
      "users": "All 60 agents and their team leads.", "outcome": "Team B collections back up 20% by end of March."}),
 "upi_autopay": ("ops_head", "We want customers to be able to pay through UPI autopay directly from the reminder.",
     {"route": "New capability.", "problem": "Many customers promise to pay but forget; about 25% of promises are missed.",
      "users": "Retail loan customers; finance reconciles the payments.", "outcome": "Missed promises down from 25% to 15% within 2 months."}),
 "team_filter": ("ops_head", "Add a team filter to the collection dashboard.",
     {"problem": "Team leads waste 15 minutes every morning working out their own team's numbers from the total.",
      "users": "8 team leads.", "outcome": "Morning check down to under 2 minutes; zero manual spreadsheets."}),
 "whatsapp_link": ("ops_head", "Please let the WhatsApp reminders include a payment link as well.",
     {"problem": "Customers reply asking how to pay and agents spend time calling them back.",
      "users": "All customers receiving reminders; agents who handle the replies.", "outcome": "Reminder-to-payment conversion up from 10% to 14% in a month."}),
 "auto_assign": ("meera", "Need a feature to auto-assign overdue accounts to agents based on language.",
     {"route": "We don't have this today.", "problem": "Customers hang up when the agent doesn't speak their language; about 1 in 5 calls.",
      "users": "Hindi, Marathi and English speaking agents, and the customers they call.", "outcome": "Hang-ups on first call down from 20% to 8% by Q2."}),
}
WEAK = {"route": "New.", "problem": "We don't have this today.", "users": "Not sure.", "outcome": "It should just work better."}
weak_mode = "--weak" in sys.argv
only = [a for a in sys.argv[2:] if not a.startswith("-")]

def score(prd, st, qa):
    f = {x["key"]: x["value"] for x in st["facts"] if not x.get("superseded_by")}
    s = {}
    s["business problem"] = bool(f.get("business_problem") or f.get("report_need") or f.get("target_metric"))
    s["affected users"] = not str(prd.get("users", "")).startswith("(") and bool(prd.get("affected_parties") or prd.get("users"))
    s["challenges solution"] = bool(prd.get("challenge")) and any("proposed solution" in q for q, _ in qa)
    s["impact & outcome"] = any(m.get("target") and not str(m["target"]).startswith("(") for m in prd.get("metrics", []))
    s["capabilities & deps"] = bool(prd.get("existing_capabilities")) or bool(prd.get("dependencies"))
    s["alternatives"] = len(prd.get("options", [])) >= 3
    s["edge cases & open qs"] = len(prd.get("edge_cases", [])) >= 3 and len(prd.get("open_questions", [])) >= 1
    s["structured PRD"] = bool(prd.get("requirements")) and all(r["acceptance"] for r in prd["requirements"]) and bool(prd.get("path"))
    return s

tot = {}
for rid, (user, text, answers) in R.items():
    if only and rid not in only: continue
    p = Platform(Settings(Path(tempfile.mkdtemp()) / "rt"), fresh=True)
    cid = p.create_case(user, text); qa = []
    for _ in range(8):
        c = p.store.get_case(cid)
        if (c["state"].get("pending") or {}).get("kind") != "question": break
        q = [m["text"] for m in p.store.messages(cid) if m["role"] == "assistant"][-1]
        kind = next((k for k, rx in KINDS if re.search(rx, q, re.I)), "other")
        a = (WEAK.get(kind) if weak_mode and not qa or weak_mode and kind in WEAK and kind not in [k for k, _, _ in qa] else None) or answers.get(kind, "I don't know.")
        qa.append((kind, q, a)); p.post_message(cid, user, a)
    c = p.store.get_case(cid); st = c["state"]; prd = st.get("prd") or {}
    sc = score(prd, st, [(q, a) for _, q, a in qa])
    for k, v in sc.items(): tot.setdefault(k, []).append(v)
    print(f"\n### {rid}: {sum(sc.values())}/8  stage={c['stage']}  ready={prd.get('ready')} {prd.get('blocking') or ''}")
    for k, q, a in qa: print(f"  [{k}] AGENT: {q.replace(chr(10), ' | ')[:230]}\n         USER : {a}")
    print("  missing:", [k for k, v in sc.items() if not v])
    if "-m" in sys.argv and prd:
        print("  MODEL options:", [(o["name"], o["deps"]) for o in prd["options"] if o.get("source") == "model"])
        for e in p.store.events(cid):
            if e["kind"] in ("llm_prd_ideas", "llm_prd_ideas_failed"): print("  ", e["kind"], json.dumps(e["payload"])[:300])
        print("  AC:", prd["requirements"][0]["acceptance"]); print("  edges:", prd["edge_cases"])
        print("  LLM $:", round(sum(r["cost_usd"] for r in p.store.all("SELECT cost_usd FROM llm_calls")), 4))
    if "-v" in sys.argv and prd:
        print(open(prd["path"], encoding="utf-8").read())
print("\nPER CAPABILITY:", {k: f"{sum(v)}/{len(v)}" for k, v in tot.items()})
print("TOTAL:", sum(sum(v) for v in tot.values()), "/", sum(len(v) for v in tot.values()))
