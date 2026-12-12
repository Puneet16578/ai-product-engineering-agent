"""Streamlit demo of the AI Product & Engineering Agent.

Runs the same platform as the FastAPI app (app/platform.py), in-process, with the offline reasoner:
no API keys, no model cost, same behaviour on every run. Each browser session gets its own fresh
sandbox, so visitors do not see or change each other's cases.

Run locally:  streamlit run streamlit_app.py
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

os.environ.setdefault("LLM_MODE", "offline")      # the hosted demo never calls a paid model

import streamlit as st  # noqa: E402

from app.config import Settings  # noqa: E402
from app.platform import Platform, PlatformError  # noqa: E402

st.set_page_config(page_title="AI Product & Engineering Agent", page_icon="🤖", layout="wide")

TYPE_WORDS = {"bug": "Bug", "config": "Configuration / operational", "feature": "New feature",
              "enhancement": "Enhancement", None: "Not classified yet"}
STAGE_WORDS = {"intake": "Gathering details", "classify": "Classifying", "investigate": "Investigating",
               "fix": "Fixing", "open_pr": "Opening PR", "follow_up": "Following up", "closed": "Closed",
               "escalated": "Escalated to an engineer", "prd": "Writing requirements", "ticketing": "Creating tickets",
               "config_change": "Config change", "explain": "Explaining", "duplicate": "Duplicate"}

SCENARIOS = [
    ("1 · Ambiguous bug", "priya", "The collection dashboard is showing incorrect numbers.",
     ["Yesterday's daily total.", "About 38,000 lower than the bank statement.",
      "→ Act as **Dev**: *Merge & release*.", "→ Act as **Priya**: `Yes, it matches the bank statement now.`"]),
    ("2 · Ambiguous requirement", "meera", "We need AI to improve agent productivity.",
     ["We just want to use AI.",
      "Team B agents sit idle between calls, so fewer customers are reached each day and overdue amounts grow.",
      "Calls per agent per hour from 9 to 11 by end of Q1.", "→ Act as **Arjun**: approve the PRD."]),
    ("3 · Incorrect initial classification", "rahul",
     "The system is not allowing agents to call customers after 7 PM. Please fix this.",
     ["Yes, that makes sense, thanks."]),
    ("4 · Conflicting requirements", "ops_head", "We need an option to download reports with full customer phone numbers.",
     ["Daily payments report used by ops leads to call back customers.", "→ Act as **Arjun**: approve the PRD.",
      "→ Act as **Kavya**: PRD tab → add `Exports must mask customer phone numbers.`",
      "→ Act as **Arjun**, then **Kavya**: *Compromise*."]),
    ("5 · Failed autonomous resolution", "priya", "Collection dashboard total for 9 Dec is wrong.",
     ["Tick **Force fixes to fail** in the sidebar *before* starting this one.",
      "It is higher than the finance report by 15,000; reversed payments seem included.",
      "→ Untick **Force fixes to fail**, act as **Dev**: *Extend budget & retry*."]),
]


# ----------------------------------------------------------------------------- session platform
def new_platform() -> Platform:
    rt = Path(tempfile.mkdtemp(prefix="agent_demo_")) / "runtime"
    return Platform(Settings(rt), fresh=True)


if "p" not in st.session_state:
    with st.spinner("Setting up a fresh sandbox for you…"):
        st.session_state.p = new_platform()
        st.session_state.cur = None
p: Platform = st.session_state.p


def act(fn, *a, **k):
    """Run a platform action; show its error instead of crashing the page."""
    try:
        with st.spinner("The agent is working…"):
            return fn(*a, **k)
    except (PlatformError, Exception) as e:  # noqa: BLE001  (demo: show any refusal to the user)
        st.session_state.flash = ("error", str(e))
        return None


def rerun():
    st.rerun()


users = p.rbac["users"]
# ----------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.title("🤖 AI Product & Engineering Agent")
    st.caption("Offline demo · no API keys · no model cost")
    if "next_user" in st.session_state:          # a scenario button switches who we act as, on the next run
        st.session_state.user = st.session_state.pop("next_user")
    st.session_state.setdefault("user", "priya")
    user = st.selectbox("Acting as", list(users), format_func=lambda u: users[u]["display"], key="user")
    role = users[user]["role"]

    st.subheader("Demo controls")
    sabotage = st.toggle("Force fixes to fail (Scenario 5)", value=p.fixer_mode == "sabotage",
                         help="Every patch the agent writes becomes a no-op, so its tests fail.")
    if sabotage != (p.fixer_mode == "sabotage"):
        p.inject_failure("fixer", "sabotage" if sabotage else None)
    c1, c2 = st.columns(2)
    if c1.button("Follow-up timer +24h", width="stretch"):
        r = act(p.tick, advance_hours=24)
        st.session_state.flash = ("info", f"Follow-up actions: {r}" if r else "Nothing due.")
        rerun()
    if c2.button("Reset sandbox", width="stretch"):
        st.session_state.p = new_platform()
        st.session_state.cur = None
        rerun()

    with st.expander("📋 The five demo scenarios", expanded=False):
        for title, who, text, steps in SCENARIOS:
            st.markdown(f"**{title}** — as *{users[who]['display']}*")
            st.code(text, language=None, wrap_lines=True)
            for s in steps:
                st.markdown(s if s.startswith(("→", "Tick")) else f"Reply: `{s}`")
            if st.button(f"Start scenario {title[0]}", key=f"start{title[0]}"):
                cid = act(p.create_case, who, text)
                if cid:
                    st.session_state.cur, st.session_state.next_user = cid, who
                rerun()
            st.divider()

flash = st.session_state.pop("flash", None)
if flash:
    getattr(st, flash[0])(flash[1])

# ----------------------------------------------------------------------------- layout
left, right = st.columns([1, 2.3], gap="large")

with left:
    st.subheader("Report a problem or ask for something")
    with st.form("new", clear_on_submit=True):
        text = st.text_area("Describe it in your own words", placeholder="e.g. The collection dashboard is showing incorrect numbers.")
        if st.form_submit_button("Submit", type="primary") and text.strip():
            cid = act(p.create_case, user, text.strip())
            if cid:
                st.session_state.cur = cid
            rerun()

    # approvals waiting for the current user's role
    pend = []
    for a in p.store.all("SELECT * FROM approvals WHERE status='pending' ORDER BY ts"):
        roles = json.loads(a["required_roles"])
        signed = [s["set"] for s in json.loads(a["payload"]).get("signed", [])]
        if any(role in rs for i, rs in enumerate(roles) if i not in signed) or role == "admin":
            pend.append(dict(a, payload=json.loads(a["payload"]), required_roles=roles))
    st.subheader(f"Waiting for you ({len(pend)})")
    if not pend:
        st.caption("Nothing needs your approval as this user.")
    for a in pend:
        with st.container(border=True):
            st.markdown(f"**{a['payload'].get('summary', a['kind'])}**  \n<small>{a['case_id']}</small>", unsafe_allow_html=True)
            if a["kind"] == "conflict":
                for pos in a["payload"].get("positions", []):
                    st.markdown(f"- *{pos['who']}* ({pos['role']}): “{pos['said']}”")
                b1, b2, b3 = st.columns(3)
                for col, d, label in ((b1, "compromise", "Compromise"), (b2, "keep_old", "Keep old"), (b3, "adopt_new", "Adopt new")):
                    if col.button(label, key=f"{a['id']}{d}"):
                        stmt = a["payload"]["options"][0] if d == "compromise" else None
                        act(p.resolve_conflict, a["id"], user, d, stmt, "decided in demo")
                        rerun()
            else:
                b1, b2 = st.columns(2)
                if b1.button("Approve", key=a["id"] + "y", type="primary"):
                    act(p.decide_approval, a["id"], user, True, "approved in demo")
                    rerun()
                if b2.button("Reject", key=a["id"] + "n"):
                    act(p.decide_approval, a["id"], user, False, "rejected in demo")
                    rerun()

    st.subheader("Cases")
    cases = p.store.all("SELECT id, title, stage, top_type, status, requester FROM cases ORDER BY created_at DESC")
    if not cases:
        st.caption("No cases yet. Submit a request, or start a scenario from the sidebar.")
    for c in cases:
        label = f"{'▶ ' if c['id'] == st.session_state.cur else ''}{c['title'][:60]}"
        if st.button(label, key="open" + c["id"], width="stretch",
                     help=f"{c['id']} · {TYPE_WORDS.get(c['top_type'], c['top_type'])} · {STAGE_WORDS.get(c['stage'], c['stage'])}"):
            st.session_state.cur = c["id"]
            rerun()

# ----------------------------------------------------------------------------- selected case
with right:
    cid = st.session_state.cur
    case = p.store.get_case(cid) if cid else None
    if not case:
        st.markdown("### 👈 Start a scenario from the sidebar, or submit a request")
        st.markdown(
            "This agent takes a request from intake to resolution:\n"
            "- **asks only what it can't look up**, one question at a time;\n"
            "- **classifies** it as a bug, configuration issue, feature, enhancement or duplicate, and changes its mind "
            "when the evidence says so;\n"
            "- for bugs, **investigates** logs, data and code, **proves** the bug with a failing test, writes a fix and "
            "opens a PR for human review, or **escalates** with everything it found;\n"
            "- for requests, **challenges the proposed solution**, grounds it in data and writes a PRD for approval;\n"
            "- **never overwrites** agreed requirements and never touches production.")
        m = p.metrics()
        st.caption(f"Sandbox: {m.get('cases', 0)} cases · {m.get('tool_calls', 0)} tool calls · mode {m.get('llm_mode')}")
        st.stop()

    stt = case["state"]
    pending = (stt.get("pending") or {}).get("kind")
    st.markdown(f"### {case['title']}")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Type", TYPE_WORDS.get(case["top_type"], case["top_type"]))
    m2.metric("Stage", STAGE_WORDS.get(case["stage"], case["stage"]))
    m3.metric("Cause", (stt.get("confirmed_cause") or {}).get("id") or "—")
    m4.metric("Waiting for", pending or "—")

    # human actions on the case
    acts = st.columns(4)
    if pending == "merge" and stt.get("pr_signoff") and not stt.get("signed_off_by"):
        if acts[0].button("✅ Sign off PR (Compliance)"):
            act(p.signoff_pr, cid, user); rerun()
    if pending == "merge":
        if acts[1].button("🔀 Merge & release PR (Engineer)", type="primary"):
            act(p.merge_pr, cid, user); rerun()
    if pending == "prod_change":
        if acts[1].button("Record production change applied (owner)"):
            act(p.config_applied, cid, user); rerun()
    if pending == "takeover":
        if acts[1].button("🔁 Extend budget & retry (Engineer)", type="primary"):
            act(p.extend_budget, cid, user); rerun()

    tab_chat, tab_prd, tab_ev, tab_tl, tab_tools = st.tabs(["💬 Chat", "📄 PRD", "🔎 Evidence", "🕒 Timeline", "🛠 Tools"])

    with tab_chat:
        for msg in p.store.messages(cid):
            who = "assistant" if msg["sender"] == "ai" else "user"
            name = "Agent" if who == "assistant" else users.get(msg["sender"], {}).get("display", msg["sender"])
            with st.chat_message(who, avatar="🤖" if who == "assistant" else "🧑"):
                st.caption(name)
                st.markdown(msg["text"].replace("\n", "  \n"))
        reply = st.chat_input(f"Reply as {users[user]['display']}…")
        if reply:
            act(p.post_message, cid, user, reply)
            rerun()

    with tab_prd:
        pv = p.prd_view(cid)
        prd = pv["prd"]
        if pv["conflict_banner"]:
            st.warning("⚠ Conflicting requirements: affected sections frozen, dependent tickets on hold, decision pending.")
        if not prd:
            st.caption("No PRD for this case (PRDs are written for features and enhancements).")
        else:
            (st.success if prd.get("ready") else st.warning)(
                "Ready for product owner approval" if prd.get("ready") else "Not ready: " + "; ".join(prd.get("blocking", [])))
            st.markdown(f"**Version {prd.get('version')}** · Recommended: **{prd.get('chosen')}**")
            st.markdown(f"**Problem.** {prd.get('problem', '')}")
            st.markdown(f"**Users.** {prd.get('users', '')}")
            if prd.get("challenge"):
                st.markdown(f"**Challenge to the proposed solution.** {prd['challenge']}")
            st.markdown("**Options**")
            st.dataframe([{k: o.get(k) for k in ("id", "name", "impact", "effort", "risk", "source")} for o in prd.get("options", [])],
                         hide_index=True, width="stretch")
            st.markdown("**Success metrics**")
            st.dataframe(prd.get("metrics", []), hide_index=True, width="stretch")
            st.markdown("**Requirements and acceptance criteria**")
            for r in prd.get("requirements", []):
                st.markdown(f"- **{r['id']}** {r['statement']}" + "".join(f"\n    - {x}" for x in r.get("acceptance", [])))
            for title, key in (("Edge cases", "edge_cases"), ("Open questions", "open_questions")):
                if prd.get(key):
                    st.markdown(f"**{title}**\n" + "\n".join(f"- {x}" for x in prd[key]))
        if pv["history"]:
            st.markdown("**Requirement ledger** (append-only: nothing is overwritten)")
            st.dataframe([{k: e.get(k) for k in ("id", "status", "statement", "source", "superseded_by")} for e in pv["history"]],
                         hide_index=True, width="stretch")
        tickets = p.store.all("SELECT id, title, status FROM tickets WHERE case_id=?", (cid,))
        if tickets:
            st.markdown("**Tickets**")
            for t in tickets:
                c1, c2 = st.columns([4, 1])
                c1.markdown(f"`{t['id']}` {t['title']} — *{t['status']}*")
                if t["status"] != "done" and c2.button("mark done", key="done" + t["id"]):
                    act(p.ticket_status, t["id"], "done", user); rerun()
        if prd or pv["history"]:
            with st.form("req", clear_on_submit=True):
                stmt = st.text_input(f"Add a stakeholder requirement as {users[user]['display']}")
                if st.form_submit_button("Add requirement") and stmt.strip():
                    act(p.add_requirement, cid, user, stmt.strip()); rerun()

    with tab_ev:
        shares = stt.get("type_shares") or {}
        if shares:
            st.markdown("**Classification shares** (code-computed from evidence)")
            st.bar_chart({TYPE_WORDS.get(k, k): v for k, v in shares.items()}, horizontal=True)
        hist = stt.get("classification_history", [])
        if hist:
            st.markdown("**Classification history:** " + " → ".join(TYPE_WORDS.get(h["to"], h["to"]) for h in hist))
        if stt.get("causes"):
            st.markdown("**Cause hypotheses**")
            st.dataframe([{"cause": c["id"], "explanation": c["label"], "score": c["score"]} for c in stt["causes"]],
                         hide_index=True, width="stretch")
        if stt.get("tags"):
            st.markdown("**Evidence**")
            st.dataframe([{"for": t["target"], "supports": "yes" if t["dir"] > 0 else "no", "strength": t["strength"],
                           "evidence": t["text"], "source": t["source"]} for t in stt["tags"]],
                         hide_index=True, width="stretch")
        if stt["fix"]["attempts"]:
            st.markdown("**Fix attempts**")
            st.dataframe([{"#": a.get("n"), "hypothesis": a["hypothesis"], "outcome": a["outcome"],
                           "failed tests": ", ".join(a.get("failed_tests") or [])} for a in stt["fix"]["attempts"]],
                         hide_index=True, width="stretch")
        if stt.get("assumptions"):
            st.markdown("**Assumptions (labelled, not hidden)**\n" + "\n".join(f"- {x}" for x in stt["assumptions"]))
        if stt.get("dropped"):
            st.markdown("**Questions not asked** (their answer could not change the outcome): " + ", ".join(stt["dropped"]))
        for label, key in (("Pull request", "pr"), ("Escalation report", "escalation_report")):
            path = (stt.get(key) or {}).get("path") if isinstance(stt.get(key), dict) else stt.get(key)
            if path and Path(path).exists():
                with st.expander(label):
                    st.markdown(Path(path).read_text(encoding="utf-8"))

    with tab_tl:
        rows = [{"time": e["ts"][11:19], "actor": e["actor"], "event": e["kind"],
                 "detail": json.dumps(e["payload"], default=str)[:160]} for e in p.store.events(cid)]
        st.dataframe(rows, hide_index=True, width="stretch", height=420)

    with tab_tools:
        calls = p.store.all("SELECT * FROM tool_calls WHERE case_id=? ORDER BY seq", (cid,))
        st.caption("Every tool call goes through the gateway with a risk class. R5 (production writes) is always denied.")
        st.dataframe([{k: c.get(k) for k in ("agent", "tool", "risk", "outcome", "summary", "latency_ms") if k in c} for c in calls],
                     hide_index=True, width="stretch", height=420)
