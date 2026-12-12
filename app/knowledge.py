"""Organisational knowledge (memory layer 3) used by the agents.

* COMPONENTS: how a request maps to a component (keywords are only a cheap
  first pass; the LLM extractor can override).
* CAUSES: the library of known cause hypotheses per component, learned from
  past incidents. Each cause names the TYPE it implies and the RESOLUTION path.
  New causes are added here (or proposed by the LLM in online mode).
* Evaluators: the CHECKS that confirm or rule out a cause using authorised
  tools. They return evidence tags; they never decide the stage - scoring code
  and policy guards do.
* UNKNOWNS: what typically has to be known per component, with predicted
  answers so the stopping rule can compute whether a question is worth asking.
* PLAYBOOKS: reproducing tests + candidate patches from previously resolved
  bugs, used by the Fixer in offline mode.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

COMPONENTS = {
    "dashboard": ["dashboard", "collection number", "collections number", "total", "numbers", "figures"],
    "dialer": ["dialer", "call customers", "calling", "call after", "calls", "7 pm", "7pm"],
    "notifier": ["whatsapp", "message", "sms", "notification", "template"],
    "reports": ["report", "export", "download", "csv"],
    "productivity": ["productivity", "agent performance", "efficiency", "agents productive", "agent activity",
                     "activity screen", "idle time"],
}

# Existing capabilities (product documentation) - used to separate feature vs enhancement.
CAPABILITIES = [
    {"id": "CAP-reports-csv", "component": "reports", "title": "Reports: CSV export of payments",
     "keywords": ["report", "export", "download", "csv"]},
    {"id": "CAP-activity", "component": "productivity", "title": "Agent activity tracking (calls, talk, idle, wrap-up)",
     "keywords": ["activity", "talk time", "idle", "wrap"]},
    {"id": "CAP-dialer-window", "component": "dialer", "title": "Calling window enforcement from config",
     "keywords": ["calling window", "call hours"]},
    {"id": "CAP-dashboard", "component": "dashboard", "title": "Collections dashboard (daily and monthly totals)",
     "keywords": ["dashboard", "collection total", "daily total", "monthly total"]},
    {"id": "CAP-whatsapp", "component": "notifier", "title": "WhatsApp payment reminders from approved templates",
     "keywords": ["whatsapp", "template"]},
    {"id": "CAP-dialer-pacing", "component": "dialer", "title": "Predictive dialer with per-team pacing ratio",
     "keywords": ["pacing ratio", "dialing ratio"]},
]

CAUSES = {
    "dashboard": [
        {"id": "tz_boundary", "label": "Daily totals cut at UTC midnight instead of IST business day",
         "implies": "bug", "resolution": "fix", "playbook": "dashboard_tz"},
        {"id": "reversal_double_count", "label": "Fully reversed payments still counted in totals",
         "implies": "bug", "resolution": "fix", "playbook": "dashboard_reversal"},
        {"id": "late_sync", "label": "Overnight payments sync job failed or ran late",
         "implies": "config", "resolution": "config_change", "runbook": "rerun_payments_sync"},
        {"id": "expectation_mismatch", "label": "Dashboard matches source data; expectation uses another scope",
         "implies": "config", "resolution": "explain"},
    ],
    "dialer": [
        {"id": "calling_window_rule", "label": "Calls blocked by the regulatory calling window (working as designed)",
         "implies": "config", "resolution": "explain"},
        {"id": "team_window_misconfigured", "label": "Team calling window set narrower than policy allows",
         "implies": "config", "resolution": "config_change"},
        {"id": "code_ignores_config", "label": "Dialer enforcement ignores the configured window",
         "implies": "bug", "resolution": "fix"},
        {"id": "pacing_low", "label": "Dialer pacing ratio set too low for a team",
         "implies": "config", "resolution": "config_change"},
    ],
    "notifier": [
        {"id": "key_expired", "label": "WhatsApp provider API key expired",
         "implies": "config", "resolution": "config_change", "runbook": "renew_provider_key"},
        {"id": "template_unapproved", "label": "Message template not approved by provider",
         "implies": "config", "resolution": "config_change"},
    ],
}

SYMPTOM_FILTER = {  # cheap first pass: which causes are plausible for the symptom words
    # Keys are regexes. A dialer symptom about neither timing nor pacing (e.g. "hangs up after 10 seconds")
    # gets no catalogued cause and takes the generic path, instead of being forced into the calling window.
    "dialer": {r"\b\d{1,2}\s*(pm|am)\b|o'clock|calling window|call(ing)? hours|after hours|evening|night":
               ["calling_window_rule", "team_window_misconfigured", "code_ignores_config"],
               r"slow|pacing|waiting|idle|between calls": ["pacing_low"],
               "_default": []},
}

UNKNOWNS = {
    "dashboard": [
        {"id": "metric_date", "fact": "date", "required": True, "ask": "user",
         "question": "Which number looks wrong (daily total, monthly total, per agent?) and for which date?",
         "why": "totals are computed per day, so I need the exact date to recompute it from the payments table",
         "example": "e.g. 'the daily total for 11 Dec'"},
        {"id": "expected", "fact": "direction", "required": True, "ask": "user",
         "question": "What number did you expect, and where does that figure come from (bank statement, finance report, another screen)? Is the dashboard higher or lower?",
         "why": "whether the dashboard is higher or lower than your reference rules out half of the possible causes",
         "example": "e.g. 'about 38,000 lower than the bank statement'",
         "predicted": [
             {"answer": "lower than the bank statement", "tags": [("tz_boundary", 1, "weak"), ("late_sync", 1, "weak")]},
             {"answer": "higher than finance", "tags": [("reversal_double_count", 1, "weak")]},
         ]},
        {"id": "recent_change", "fact": "recent_deploy", "required": False, "ask": "tool",
         "question": "Did anything change recently in the dashboard?", "tool": "deploy_history"},
        {"id": "browser", "fact": "browser", "required": False, "ask": "user",
         "question": "Which browser are you using?",
         "predicted": [{"answer": "Chrome", "tags": []}, {"answer": "Edge", "tags": []}]},
    ],
    "dialer": [
        {"id": "team", "fact": "team", "required": False, "ask": "tool", "tool": "search_logs",
         "question": "Which team is affected?"},
        {"id": "recent_change", "fact": "recent_deploy", "required": False, "ask": "tool", "tool": "deploy_history",
         "question": "Did anything change recently in the dialer?"},
    ],
    "notifier": [
        {"id": "scope", "fact": "scope", "required": False, "ask": "tool", "tool": "search_logs",
         "question": "Is it all customers or a specific template?"},
    ],
    "productivity": [
        # Asked one at a time: problem first (grounded in the activity data shown with it), then the
        # number that should move, then scope. Seen in a demo run: asked together, one reply was
        # filed as both the metric and the scope.
        {"id": "pm_problem", "fact": "business_problem", "required": True, "ask": "user", "free_text": True,
         "question": "Looking at that data, which problem should this solve first: idle time waiting between calls, time spent on notes and wrap-up after calls, or something else? And what does it cost the business today?"},
        {"id": "pm_metric", "fact": "target_metric", "required": True, "ask": "user", "free_text": True,
         "question": "Which outcome matters most to leadership here (calls per hour, promise-to-pay rate, amount collected), and what target would count as success?"},
        {"id": "pm_scope", "fact": "teams_in_scope", "required": True, "ask": "user", "free_text": True,
         "question": "Which teams are in scope, and is there a deadline or budget constraint?"},
    ],
    "reports": [
        {"id": "pm_need", "fact": "report_need", "required": True, "ask": "user", "free_text": True,
         "question": "Which report do you need to download, who uses it, and what decision does it support?"},
    ],
}


# Product discovery for any feature/enhancement without a component-specific question set.
# Asked one at a time, in this order, only if not already known.
UNKNOWNS["_product"] = [
    {"id": "pm_problem", "fact": "business_problem", "required": True, "ask": "user", "free_text": True,
     "question": "What problem would this solve: what happens today without it, how often, and what does it cost (time, money, missed collections)?",
     "why": "the request names a solution; the problem behind it decides whether it is the right one",
     "example": "e.g. 'agents log visits on paper and we see them two days late'"},
    {"id": "pm_users", "fact": "affected_users", "required": True, "ask": "user", "free_text": True,
     "question": "Who would use it, roughly how many people, and who else is affected (customers, team leads, finance, compliance)?",
     "why": "users and affected parties decide scope, permissions and rollout",
     "example": "e.g. '40 field agents in Pune and Nagpur; their team leads review visits'"},
    {"id": "pm_outcome", "fact": "expected_outcome", "required": True, "ask": "user", "free_text": True,
     "question": "How will we know it worked: which number should move, from what to what, and by when?",
     "why": "a measurable outcome turns the idea into something that can be accepted or rejected",
     "example": "e.g. 'missed EMIs down from 12% to 8% within 3 months'"},
]

# Domain knowledge as data: when a request touches one of these areas, these are the edge cases,
# dependencies, affected parties and lighter alternatives a product manager would raise.
PRODUCT_DIMENSIONS = {
    "customer_messaging": {
        "match": r"whatsapp|sms|reminder|message|notif|template|link",
        "parties": ["customers (receive the message)", "compliance (consent, template approval)"],
        "deps": ["WhatsApp Business API and approved templates (notifier)", "customer contact consent / opt-out list"],
        "edge": ["customer has opted out or has no WhatsApp", "template not approved or API key expired",
                 "message delivered outside permitted hours"],
        "alt": []},
    "payments": {
        "match": r"pay|upi|autopay|mandate|emi|link",
        "parties": ["customers (pay)", "finance (reconciliation)"],
        "deps": ["payment gateway / UPI provider integration", "reconciliation with the bank statement"],
        "edge": ["payment fails or is pending for hours", "duplicate or partial payment", "payment made after the account moved to legal",
                 "customer revokes the mandate"],
        "alt": [("Payment link in the reminder (no mandate)", "lets customers pay in one tap without a recurring mandate", "S")]},
    "field_mobile": {
        "match": r"mobile|app|field|visit|offline|gps|location",
        "parties": ["field agents", "team leads who review visits"],
        "deps": ["device management and app distribution", "authentication for agents outside the office"],
        "edge": ["no network during the visit (offline capture and later sync)", "lost or stolen phone holding customer data",
                 "location capture without consent"],
        "alt": [("Mobile-friendly web form for visit logging", "same data capture without building and distributing an app", "S"),
                ("WhatsApp-based visit check-in", "zero install; structured message parsed into the system", "M")]},
    "agent_ranking": {
        "match": r"leaderboard|rank|compet|top agent|who collected|gamif|incentive",
        "parties": ["agents (ranked)", "team leads", "compliance (recovery conduct)"],
        "deps": ["per-agent collection totals (dashboard data)"],
        "edge": ["agents with harder portfolios always rank low (unfair comparison)",
                 "pressure to rank pushes aggressive recovery calls (RBI fair practices risk)",
                 "reversed payments must not count towards rank"],
        "alt": [("Team-level weekly summary instead of individual ranking", "keeps motivation without public individual comparison", "S"),
                ("Personal progress vs own target", "motivates without ranking agents against each other", "S")]},
    "language_assignment": {
        "match": r"language|hindi|marathi|regional|assign|allocat|route",
        "parties": ["agents", "customers", "team leads (workload balance)"],
        "deps": ["customer preferred language field", "agent language skills field", "allocation logic in the dialer"],
        "edge": ["customer language unknown or mixed", "too few agents for one language (queue imbalance)",
                 "agent absent: fallback assignment"],
        "alt": [("Language tag + filtered queue (agents pick)", "no automatic allocation; lower risk", "S")]},
    "access_filtering": {
        "match": r"filter|own team|per team|role|permission|view|only see",
        "parties": ["team leads", "operations head"],
        "deps": ["role and team membership (RBAC)"],
        "edge": ["agent moves team mid-month: which team gets the history", "lead of several teams",
                 "filtered totals must add up to the unfiltered total"],
        "alt": [("Saved per-team view / scheduled per-team email", "same outcome without a new filter control", "S")]},
    "export_data": {
        "match": r"export|download|csv|report",
        "parties": ["operations users", "compliance (PII)"],
        "deps": ["reports module (CSV export)"],
        "edge": ["very large date ranges", "role without access to phone numbers", "dates exported in IST, not UTC"],
        "alt": []},
}


PAIN = re.compile(r"paper|manual|late|delay|lost|miss|forget|hang up|hangs up|wait|slow|error|complain|cost|takes? \d|"
                  r"hours|days|\blow\b|drop|call us|reply asking|can't|cannot|unable|confus", re.I)


def weak_pm_answer(uid: str, answer: str) -> str | None:
    """Why an answer to a discovery question does not answer it (None if it does). A product manager
    would push back on these instead of writing them into the PRD."""
    a = answer.strip().lower()
    if uid == "pm_problem":
        if re.match(r"^(we )?(don'?t|do not) have (this|it|anything)|^(it'?s |this is |a )?(new|brand new)\b", a) or len(a.split()) < 5:
            return "That tells me it doesn't exist yet, but not what goes wrong today without it."
        # "We just want to use AI" restates the solution; it names no pain.
        if re.search(r"\b(want|need|use|using|add|get|have)\b.{0,20}\b(ai|automation|tool|feature|app)\b", a) and not PAIN.search(a) \
                and not re.search(r"idle|wrap|notes|between calls|fewer|too (much|many|long)|overdue", a):
            return "That restates the solution. What goes wrong today that it should fix?"
    if uid == "pm_outcome" and not re.search(r"%|percent|\bfrom\b.+\bto\b|reduc|increas|\bcut\b|fewer|lower|higher|faster|"
                                            r"\bdown\b|\bup\b|improv|target|zero|no more|within", a):
        return "That describes who or what is involved, but not which number should change or by how much."
    if uid == "pm_metric" and not re.search(r"\d", a):
        return "That names what matters, but not the number that would count as success (for example 'calls per hour from 9 to 11')."
    if uid in ("pm_users", "pm_scope") and not re.search(r"agent|lead|customer|manager|staff|team|user|finance|compliance|ops|people|"
                                          r"everyone|\ball\b|\d", a):
        return "I still don't know who would use it or who else it affects."
    return None


def product_dimensions(text: str) -> list[str]:
    t = text.lower()
    return [k for k, d in PRODUCT_DIMENSIONS.items() if re.search(d["match"], t)]


# Used when the component has no investigation playbook (e.g. "payment links"): gather what an
# engineer would need before escalating, instead of escalating with nothing.
UNKNOWNS["_generic"] = [
    {"id": "symptom", "fact": "symptom", "required": True, "ask": "user", "free_text": True,
     "question": "What exactly happens when it fails (an error message, a blank page, wrong data), and what should happen instead? If there is an error text, please paste it.",
     "why": "the exact failure (error text, status, what the screen shows) is what an engineer searches the logs for",
     "example": "e.g. 'the link opens a page that says Error 404'"},
    {"id": "affected", "fact": "affected_scope", "required": True, "ask": "user", "free_text": True,
     "question": "Who is affected (everyone, or only some customers, teams or devices) and since when?",
     "why": "whether everyone or only some people are affected separates an outage from a data or configuration problem",
     "example": "e.g. 'only customers on Android, since this morning'"},
]


def compose_question(u: dict, facts: dict) -> str:
    """Ask only for what is still missing, and refer to what the user already told us."""
    uid = u["id"]
    if uid == "metric_date":
        src = facts.get("expected_source")
        if src:
            ref = {"finance": "the finance figure", "excel": "the Excel sheet"}.get(src, f"the {src}")
            return f"For which date doesn't the dashboard match {ref}, and is it the daily total, the monthly total or a per-agent figure?"
        if facts.get("direction"):
            return f"You said the dashboard is {facts['direction']} than expected. For which date, and which figure (daily total, monthly total, per agent)?"
        return u["question"]
    if uid == "expected":
        src = facts.get("expected_source")
        ref = {"finance": "the finance figure", "excel": "the Excel sheet"}.get(src, f"the {src}") if src else "the figure you expected"
        q = f"Is the dashboard higher or lower than {ref}"
        q += ", and by roughly how much?" if not facts.get("amount") else "?"
        if not src:
            q += " Where does your expected figure come from (bank statement, finance report, another screen)?"
        if facts.get("date"):
            from .voice import day
            q = f"On {day(facts['date'])}, " + q[0].lower() + q[1:]
        return q
    if uid == "affected" and facts.get("since"):
        return "Who is affected: everyone, or only some customers, teams or devices?"
    if uid == "affected" and facts.get("affected_scope"):
        return "Since when has this been happening?"
    return u["question"]


ABSOLUTES = re.compile(r"\b(always|every ?day|every ?time|everyone|everybody|never works|all the time|nothing works|completely broken|for everyone)\b")


# Where each component's code lives (used when there is no playbook for it).
COMPONENT_FILES = {"dashboard": "collections_app/dashboard.py", "dialer": "collections_app/dialer.py",
                   "notifier": "collections_app/notifier.py", "reports": "collections_app/reports.py"}
_TERM_STOP = {"customer", "customers", "agent", "agents", "please", "since", "today", "yesterday", "showing", "shows",
              "there", "their", "every", "everyone", "about", "after", "before", "which", "would", "should", "could",
              "being", "still", "really", "some", "team", "leads", "page", "working", "system", "issue", "problem",
              # in every module of this app, so they locate nothing
              "payment", "payments", "amount", "collection", "collections", "sent", "send"}
# Words that match code identifiers by accident ("field agents" vs EXPORT_FIELDS).
CODE_STOP = {"field", "fields", "collect", "data", "list", "name", "value", "item", "type", "week", "love", "need", "want",
             "feature", "option", "able", "most"}


def search_terms(text: str, facts: dict | None = None) -> list[str]:
    """Terms to search code and logs for: error codes and quoted text first, then content words
    reduced to a stem ('unmasked' -> 'mask', 'opening' -> 'open')."""
    t = f"{text} {(facts or {}).get('symptom', '')}"
    out = re.findall(r"\b[45]\d\d\b", t) + re.findall(r"['\"]([^'\"]{3,40})['\"]", t)
    for w in re.findall(r"[a-z]{4,}", t.lower()):
        if w in _TERM_STOP:
            continue
        w = re.sub(r"^un(?=[a-z]{4})", "", w)
        w = re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 5 else w
        if len(w) >= 4 and w not in out:
            out.append(w)
    return out[:6]


# Duplicate matching compares normalised concepts, not surface words: "not receiving WhatsApp
# messages" and "WhatsApp reminders are not reaching customers" are the same report.
_SYN = {"reach": "receiv", "get": "receiv", "arriv": "receiv", "deliver": "receiv", "come": "receiv",
        "reminder": "messag", "sms": "messag", "notification": "messag", "total": "number", "figur": "number",
        "amount": "number", "incorrect": "wrong", "off": "wrong", "low": "wrong", "high": "wrong", "inflat": "wrong",
        "short": "wrong", "mismatch": "wrong", "broken": "wrong", "fail": "wrong", "customer": "custom",
        "client": "custom", "agent": "agent", "call": "call", "dial": "call"}
_STOP = {"the", "are", "our", "for", "and", "with", "that", "this", "looks", "look", "seem", "seems", "showing", "show",
         "shows", "very", "too", "please", "is", "was", "its", "it's", "has", "have", "been", "some", "any", "all"}


def concepts(text: str) -> set:
    out = set()
    for w in re.findall(r"[a-z']+", text.lower()):
        if len(w) < 3 or w in _STOP:
            continue
        stem = re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 4 else w
        out.add(_SYN.get(stem, _SYN.get(w, stem)))
    return out


def detect_component(text: str) -> str | None:
    t = text.lower()
    best, score = None, 0
    for comp, kws in COMPONENTS.items():
        s = sum(1 for k in kws if k in t)
        if s > score:
            best, score = comp, s
    return best


def symptom_match(component: str | None, text: str) -> bool:
    """The text names a specific catalogued symptom of this component (e.g. dialer 'waiting between calls')."""
    filt = SYMPTOM_FILTER.get(component or "") or {}
    return any(k != "_default" and re.search(k, text.lower()) for k in filt)


def causes_for(component: str | None, text: str) -> list[dict]:
    all_c = CAUSES.get(component or "", [])
    filt = SYMPTOM_FILTER.get(component or "")
    if not filt:
        return [dict(c, score=0) for c in all_c]
    t = text.lower()
    ids = None
    for word, cids in filt.items():
        if word != "_default" and re.search(word, t):
            ids = cids
    ids = filt["_default"] if ids is None else ids
    return [dict(c, score=0) for c in all_c if c["id"] in ids]


def ist_date(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).date().isoformat()


def ist_hhmm(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).strftime("%H:%M")


# ------------------------------------------------------------ evaluators ----
def _tag(cause, d, strength, text, source):
    return {"target": cause, "kind": "cause", "dir": d, "strength": strength, "text": text, "source": source}


def eval_dashboard(t, facts: dict, today: str) -> list[dict]:
    """t(tool, **args) -> data | None (None = evidence unavailable)."""
    tags = []
    date = facts.get("date") or (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    api = t("call_sandbox_api", endpoint="dashboard.daily_total", date=date)
    rows = t("query_db", sql="SELECT ts, amount, reversed, reversed_amount FROM payments")
    if api is not None and rows is not None:
        day = [r for r in rows["rows"] if ist_date(r["ts"]) == date]
        source = sum(r["amount"] - (r["reversed_amount"] if r["reversed"] else 0) for r in day)
        early = sum(r["amount"] - (r["reversed_amount"] if r["reversed"] else 0) for r in day if ist_hhmm(r["ts"]) < "05:30")
        full_rev = sum(r["amount"] for r in day if r["reversed"] and r["reversed_amount"] >= r["amount"])
        gap = round(api["value"] - source, 2)
        facts["_measured"] = {"date": date, "dashboard": api["value"], "source": source, "gap": gap}
        fact = (f"Dashboard API total for {date} = {api['value']:,.0f}; direct query on payments (IST day, net of "
                f"reversals) = {source:,.0f}; gap = {gap:,.0f}")
        if abs(gap) < 1:
            if not day:
                tags.append(_tag("expectation_mismatch", 1, "weak",
                                 f"No payments recorded for {date} in the source table; the expected figure must come from another scope or date", "query_db"))
            tags += [_tag("expectation_mismatch", 1, "strong", fact + " (dashboard matches source)", "query_db+api"),
                     _tag("tz_boundary", -1, "strong", fact, "query_db+api"),
                     _tag("reversal_double_count", -1, "strong", fact, "query_db+api")]
        else:
            tags.append(_tag("expectation_mismatch", -1, "strong", fact + " (dashboard disagrees with source)", "query_db+api"))
            if gap < 0 and early and abs(-gap - early) < 1:
                tags.append(_tag("tz_boundary", 1, "strong",
                                 f"Gap {gap:,.0f} equals payments made 00:00-05:30 IST on {date} ({early:,.0f})", "query_db"))
            elif gap < 0:
                tags.append(_tag("tz_boundary", -1, "weak", f"Gap {gap:,.0f} does not match early-IST payments", "query_db"))
            if gap > 0 and full_rev and abs(gap - full_rev) < 1:
                tags.append(_tag("reversal_double_count", 1, "strong",
                                 f"Gap +{gap:,.0f} equals fully reversed payments on {date} ({full_rev:,.0f})", "query_db"))
            elif gap <= 0:
                tags.append(_tag("reversal_double_count", -1, "strong",
                                 "Dashboard is lower than source, so double counting cannot explain it", "query_db"))
    src = t("code_search", term="def _business_date")
    if src is not None and src["hits"]:
        body = t("code_search", term="ts[:10]")
        if body is not None and body["hits"]:
            tags.append(_tag("tz_boundary", 1, "weak",
                             f"Code: {body['hits'][0]['file']}:{body['hits'][0]['line']} buckets by `{body['hits'][0]['text']}` (UTC date string)", "code_search"))
    deps = t("deploy_history", service="dashboard")
    if deps is not None and deps["deploys"]:
        d = deps["deploys"][0]
        if d["ts"][:10] >= (datetime.fromisoformat(today) - timedelta(days=7)).date().isoformat():
            for c in ("tz_boundary", "reversal_double_count"):
                tags.append(_tag(c, 1, "weak", f"Recent deploy {d['id']} ({d['ts'][:10]}) touched {d['files']}: {d['summary']}", "deploy_history"))
    jobs = t("job_runs", job="payments_sync")
    if jobs is not None and jobs["runs"]:
        last = jobs["runs"][0]
        if last["status"] != "success":
            tags.append(_tag("late_sync", 1, "strong", f"payments_sync run at {last['ts']} status={last['status']}", "job_runs"))
        else:
            tags.append(_tag("late_sync", -1, "strong", f"payments_sync ran successfully at {last['ts']}", "job_runs"))
    d = facts.get("direction")
    if d == "lower":
        tags += [_tag("tz_boundary", 1, "weak", "User: dashboard lower than expected", "user"),
                 _tag("reversal_double_count", -1, "weak", "User: dashboard lower than expected", "user")]
    elif d == "higher":
        tags += [_tag("reversal_double_count", 1, "weak", "User: dashboard higher than expected", "user"),
                 _tag("tz_boundary", -1, "weak", "User: dashboard higher than expected", "user")]
    return tags


def eval_dialer(t, facts: dict, today: str) -> list[dict]:
    tags = []
    logs = t("search_logs", service="dialer", event="call_rejected")
    team = facts.get("team")
    if logs is not None and logs["count"]:
        reasons = {l.get("reason") for l in logs["lines"]}
        team = team or logs["lines"][0].get("team")
        times = sorted(ist_hhmm(l["ts"]) for l in logs["lines"])
        tags.append(_tag("calling_window_rule", 1, "weak",
                         f"{logs['count']} dialer rejections {times[0]}-{times[-1]} IST with reason {', '.join(reasons)}", "search_logs"))
    cfg = t("read_config", prefix="calling_window")
    rules = t("read_rules", component="dialer")
    if cfg is not None and rules is not None:
        c = {r["key"]: r for r in cfg["config"]}
        g_end = c.get("calling_window_end", {}).get("value")
        t_end = c.get(f"calling_window_end.{team}", {}).get("value") if team else None
        eff = t_end or g_end
        rule = next((r for r in rules["rules"] if r["id"].startswith("R-CALL")), None)
        allowed_end = rule["value_end"] if rule else None
        # product/team-specific rule allowing later calls
        for r in rules["rules"]:
            if r["scope"] == team and r["value_end"]:
                allowed_end = r["value_end"]
        if rule:
            src = f"Rule {rule['id']}: {rule['name']} (source: {rule['source']}, owner: {rule['owner_role']})"
            if eff == allowed_end:
                tags += [_tag("calling_window_rule", 1, "strong", f"Effective window end {eff} for {team or 'all'} equals allowed end {allowed_end}. {src}", "read_config+read_rules"),
                         _tag("team_window_misconfigured", -1, "strong", f"Team window equals policy ({eff})", "read_config")]
            elif eff and allowed_end and eff < allowed_end:
                tags += [_tag("team_window_misconfigured", 1, "strong", f"calling_window_end.{team}={eff} but policy for {team} allows until {allowed_end}", "read_config+read_rules"),
                         _tag("calling_window_rule", -1, "strong", f"Window {eff} is narrower than policy {allowed_end}", "read_config")]
                if logs is not None and logs["count"]:
                    early = [ist_hhmm(l["ts"]) for l in logs["lines"] if ist_hhmm(l["ts"]) < allowed_end]
                    if early:
                        tags.append(_tag("team_window_misconfigured", 1, "weak",
                                         f"{len(early)} calls rejected at {early[0]}-{early[-1]} IST, inside the allowed policy window", "search_logs"))
        if eff:
            hh, mm = map(int, eff.split(":"))
            before = f"{(hh * 60 + mm - 5) // 60:02d}:{(hh * 60 + mm - 5) % 60:02d}"
            r1 = t("call_sandbox_api", endpoint="dialer.can_call", time=before, team=team)
            if r1 is not None:
                if r1["allowed"]:
                    tags.append(_tag("code_ignores_config", -1, "strong", f"Sandbox reproduction: call at {before} allowed, matches configured end {eff}", "call_sandbox_api"))
                else:
                    tags.append(_tag("code_ignores_config", 1, "strong", f"Sandbox reproduction: call at {before} blocked although config allows until {eff}", "call_sandbox_api"))
    if any(c for c in ("pacing_low",) if c in facts.get("_candidates", [])):
        for tm in ("team_a", "team_b"):
            r = t("call_sandbox_api", endpoint="dialer.pacing", team=tm)
            if r is not None and r["ratio"] < 1.5:
                tags.append(_tag("pacing_low", 1, "strong", f"dialer_pacing_ratio.{tm}={r['ratio']} (default 2.5)", "call_sandbox_api"))
                act = t("query_db", sql="SELECT team, AVG(idle_min) idle FROM agent_activity GROUP BY team")
                if act is not None:
                    idle = {a["team"]: a["idle"] for a in act["rows"]}
                    others = [v for k, v in idle.items() if k != tm]
                    if others and idle.get(tm, 0) > 1.5 * max(others):
                        tags.append(_tag("pacing_low", 1, "weak", f"{tm} idle time {idle[tm]:.0f} min/shift vs {max(others):.0f} for other teams", "query_db"))
    return tags


def eval_notifier(t, facts: dict, today: str) -> list[dict]:
    tags = []
    logs = t("search_logs", service="notifier", event="whatsapp_send_failed")
    if logs is not None:
        if logs["count"]:
            errs = {l.get("error") for l in logs["lines"]}
            tags.append(_tag("key_expired", 1 if "AUTH_KEY_EXPIRED" in errs else -1, "strong",
                             f"{logs['count']} send failures, errors={sorted(errs)}", "search_logs"))
        else:
            tags.append(_tag("key_expired", -1, "weak", "No send failures in logs", "search_logs"))
    cfg = t("read_config", prefix="whatsapp")
    if cfg is not None:
        c = {r["key"]: r["value"] for r in cfg["config"]}
        exp = c.get("whatsapp_api_key_expires_at")
        if exp and exp < today:
            tags.append(_tag("key_expired", 1, "strong", f"whatsapp_api_key_expires_at={exp} is before today {today}", "read_config"))
        st = c.get("whatsapp_template_status", "approved")
        tags.append(_tag("template_unapproved", 1 if st != "approved" else -1, "strong", f"template status={st}", "read_config"))
    return tags


EVALUATORS = {"dashboard": eval_dashboard, "dialer": eval_dialer, "notifier": eval_notifier}


# --------------------------------------------------------------- playbooks ----
REPRO_TZ = '''from collections_app import dashboard


def test_repro_payment_at_0100_ist_counts_in_that_ist_day():
    # 01:00 IST on 11 Dec is 19:30 UTC on 10 Dec
    rows = [{"ts": "2026-12-10T19:30:00Z", "amount": 1000, "reversed": 0, "reversed_amount": 0}]
    assert dashboard.daily_total(rows, "2026-12-11") == 1000
'''

REPRO_REV = '''from collections_app import dashboard


def test_repro_full_reversal_counts_zero():
    rows = [{"ts": "2026-12-09T09:00:00Z", "amount": 15000, "reversed": 1, "reversed_amount": 15000}]
    assert dashboard.daily_total(rows, "2026-12-09") == 0
'''

PLAYBOOKS = {
    "dashboard_tz": {
        "repro_test": REPRO_TZ,
        "candidates": [
            {"hypothesis": "H0: timestamps carry a stray 'Z'; strip it before taking the date",
             "edits": [{"path": "collections_app/dashboard.py",
                        "old": "    return ts[:10]",
                        "new": "    return ts.replace(\"Z\", \"\")[:10]"}]},
            {"hypothesis": "H1: business date must be the IST calendar date of the UTC timestamp",
             "edits": [{"path": "collections_app/dashboard.py",
                        "old": "    return ts[:10]",
                        "new": "    return parse_ts(ts).astimezone(IST).date().isoformat()"}]},
        ],
    },
    "dashboard_reversal": {
        "repro_test": REPRO_REV,
        "candidates": [
            {"hypothesis": "H1: reversed rows should be excluded from totals",
             "edits": [{"path": "collections_app/dashboard.py",
                        "old": "    # Partial refunds: only the retained part counts.\n",
                        "new": "    if p.get(\"reversed\"):\n        return 0.0\n    # Partial refunds: only the retained part counts.\n"}]},
            {"hypothesis": "H2: reversals must subtract the reversed amount (covers full and partial reversals)",
             "edits": [{"path": "collections_app/dashboard.py",
                        "old": "    # Partial refunds: only the retained part counts.\n    if p.get(\"reversed\") and p.get(\"reversed_amount\", 0) < p[\"amount\"]:\n        return p[\"amount\"] - p[\"reversed_amount\"]\n    return p[\"amount\"]",
                        "new": "    # Any reversal (full or partial) subtracts the reversed amount.\n    if p.get(\"reversed\"):\n        return p[\"amount\"] - p.get(\"reversed_amount\", 0)\n    return p[\"amount\"]"}]},
        ],
    },
}

RUNBOOKS = {
    "rerun_payments_sync": "Owner re-runs payments_sync for the failed date; agent re-compares totals afterwards.",
    "renew_provider_key": "Owner renews WhatsApp provider key in the provider console, updates whatsapp_api_key_expires_at, failed batch re-sent after approval; agent checks delivery rate.",
}
