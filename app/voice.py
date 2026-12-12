"""Plain, friendly wording for everything the agent says to people in chat.

The person who raises a request is usually not an engineer. So the chat uses everyday words, short
sentences, real dates ("11 Dec") and amounts ("₹38,000"), and always says what happens next.
Technical detail (scores, evidence tags, tool names, test names, internal ids) is not lost: it
stays in the Evidence, Timeline and Tools tabs and in the PR, PRD and escalation files.

All wording is fixed templates, so it costs no model credit and reads the same in every mode.
"""
from __future__ import annotations

import re
from datetime import date

# What each cause means, said the way you would explain it to the person who reported it.
CAUSE_PLAIN = {
    "tz_boundary": "the dashboard was ending each day at midnight UTC instead of midnight India time, "
                   "so payments made late in the evening were counted on the wrong day",
    "reversal_double_count": "payments that were fully reversed (refunded) were still being added to the totals",
    "late_sync": "the overnight payment sync failed or ran late, so some payments weren't loaded yet",
    "expectation_mismatch": "the dashboard matches the payment records; the figure you're comparing it with "
                            "seems to cover something different (another date range, team or source)",
    "calling_window_rule": "calls after 7 PM are blocked on purpose. The RBI's fair-practice rules for recovery "
                           "calls only allow calling customers between 8 AM and 7 PM",
    "team_window_misconfigured": "your team's calling hours are set to end earlier than the policy allows",
    "code_ignores_config": "the dialer isn't using the calling hours that are configured",
    "pacing_low": "the dialer is set to dial too few numbers at a time for your team, so agents wait between calls",
    "key_expired": "the access key for the WhatsApp provider has expired, so messages can't be sent",
    "template_unapproved": "the message template hasn't been approved by the WhatsApp provider yet",
}

# Short names for causes, used when listing possibilities.
CAUSE_SHORT = {
    "tz_boundary": "a time-zone problem in how days are counted",
    "reversal_double_count": "reversed payments still being counted",
    "late_sync": "a delay in the overnight payment sync",
    "expectation_mismatch": "the two figures covering different things",
    "calling_window_rule": "the legal calling hours",
    "team_window_misconfigured": "your team's calling-hours setting",
    "code_ignores_config": "the dialer ignoring its settings",
    "pacing_low": "the dialer speed setting",
    "key_expired": "an expired provider key",
    "template_unapproved": "an unapproved message template",
}

ROLE_WORDS = {"product_owner": "the product owner", "compliance": "Compliance", "team_lead": "the team lead",
              "engineer": "an engineer", "config_owner": "the owner of that setting", "requester": "the requester"}

SOURCE_WORDS = {"bank statement": "the bank statement", "finance": "the finance report", "report": "the report",
                "excel": "the Excel sheet"}


# ----------------------------------------------------------------------------- small helpers
def first_name(display: str | None, fallback: str = "") -> str:
    """'Priya (Ops, team A)' -> 'Priya'. A role-only label such as 'Ops head' or 'Admin' gives no name."""
    if not display or " (" not in display:
        return ""
    return display.split(" (")[0].split()[0]


def day(value) -> str:
    """'2026-12-11' -> '11 Dec'. Anything else is returned unchanged."""
    try:
        d = date.fromisoformat(str(value)[:10])
        return f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return str(value)


def money(v) -> str:
    try:
        return f"₹{float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def team(v) -> str:
    """'team_b' -> 'Team B'."""
    m = re.fullmatch(r"team[_ ]?([a-z0-9]+)", str(v).strip(), re.I)
    return f"Team {m.group(1).upper()}" if m else str(v)


def lower_first(s: str) -> str:
    return s[:1].lower() + s[1:] if s and not s[:2].isupper() else s


def join_words(items: list[str], word: str = "and") -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" {word} " + items[-1]


def roles(role_sets) -> str:
    """[["product_owner", "admin"], ["compliance", "admin"]] -> 'the product owner and Compliance'."""
    names = []
    for rs in role_sets:
        r = next((x for x in rs if x != "admin"), rs[0])
        names.append(ROLE_WORDS.get(r, r.replace("_", " ")))
    return join_words(list(dict.fromkeys(names)))


def cause_plain(cause: dict) -> str:
    if cause.get("id") in CAUSE_PLAIN:
        return CAUSE_PLAIN[cause["id"]]
    label = re.sub(r"^(LLM|Learned from [A-Z0-9-]+):\s*", "", cause.get("label", "")).rstrip(".")
    return lower_first(label) or "a fault in the code"


def test_words(failed: str) -> str:
    """'tests/test_dashboard.py::test_partial_refund_counted_net' -> 'partial refund counted net'."""
    names = [re.sub(r"^test_", "", t.split("::")[-1]).replace("_", " ") for t in re.split(r",\s*", failed or "") if t]
    return join_words(names)


# ----------------------------------------------------------------------------- intake
def greeting(name: str) -> str:
    return f"Thanks for raising this, {name}." if name else "Thanks for raising this."


def facts_sentence(f: dict) -> str | None:
    """What the person has told me so far, repeated back in their terms."""
    parts = []
    if f.get("date"):
        parts.append(f"you're looking at the figures for {day(f['date'])}")
    direction, amount, src = f.get("direction"), f.get("amount"), SOURCE_WORDS.get(f.get("expected_source"), f.get("expected_source"))
    if direction in ("higher", "lower"):
        more = "more" if direction == "higher" else "less"
        if isinstance(amount, (int, float)) and amount:
            parts.append(f"the dashboard shows about {money(amount)} {more} than {src or 'you expected'}")
        else:
            parts.append(f"the dashboard shows {more} than {src or 'you expected'}")
    if f.get("symptom"):
        parts.append(f"what you see is: \"{str(f['symptom']).strip().rstrip('.')[:160]}\"")
    if f.get("team"):
        parts.append(f"it affects {team(f['team'])}")
    if f.get("affected_scope"):
        parts.append(f"it affects {lower_first(str(f['affected_scope']))}")
    if f.get("since"):
        parts.append(f"it started {f['since']}")
    return ("Got it: " + join_words(parts) + ".") if parts else None


def checked_sentence(facts: list[dict], component: str | None) -> str | None:
    """What tools already told me, so I don't ask the person for it."""
    out = []
    for fct in facts:
        k, v = fct["key"], str(fct["value"])
        if k == "recent_deploy":
            m = re.match(r"(\S+) on (\S+): (.*)", v)
            if m:
                out.append(f"I've already checked the release history: the {component or 'system'} was last changed on "
                           f"{day(m.group(2))} ({lower_first(m.group(3)).rstrip('.')}, change {m.group(1)}), so I'll look at that too.")
        elif k in ("team", "affected_scope", "scope"):
            out.append(f"The logs show this affecting {team(v)}.")
    return " ".join(out) or None


def questions(qs: list[str], followup: bool = False) -> str:
    lead = "Thanks. I still need one detail. " if followup else ""
    if len(qs) == 1:
        return lead + qs[0]
    return (lead or "A couple of quick questions so I can check the right thing:") + "\n" + \
        "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1))


NATURE_QUESTION = ("Just so I send this to the right place: is this (a) something that used to work and is now broken, "
                   "(b) a change to something you already have, or (c) something new that you don't have today?")


def correction(changed: list[tuple]) -> str:
    words = {"date": "the date", "direction": "whether it is higher or lower", "amount": "the difference",
             "expected_source": "what you're comparing with"}
    fmt = lambda k, v: day(v) if k == "date" else money(v) if k == "amount" else SOURCE_WORDS.get(v, v)  # noqa: E731
    return "Thanks for the correction. I've updated " + join_words(
        [f"{words.get(k, k)} from {fmt(k, a)} to {fmt(k, b)}" for k, a, b in changed]) + "."


# ----------------------------------------------------------------------------- classification
def capability_words(cap: str | None) -> str | None:
    """'Reports: CSV export of payments' -> 'the CSV export of payments in Reports'."""
    if not cap:
        return None
    cap = re.sub(r"^Existing capability:\s*", "", str(cap)).strip().rstrip(".")
    m = re.match(r"([A-Z][\w ]{1,30}):\s*(.+)", cap)
    return f"the {m.group(2)} in {m.group(1)}" if m else cap


def found_sentence(caps: list, rules: list, gaps: list) -> str | None:
    """What already exists, which rules apply and which data is missing, in plain words."""
    parts = []
    for c in caps[:2]:
        parts.append(f"we already have {capability_words(c)}")
    for r in rules[:2]:
        m = re.match(r"(R-[A-Z]+-\d+):\s*(.+?)(?:\s*\(owner (\w+)\))?\.?$", str(r))
        if m:
            owner = ROLE_WORDS.get(m.group(3), m.group(3)) if m.group(3) else None
            parts.append(f"rule {m.group(1)} says: \"{m.group(2).rstrip('.')}\"" + (f" ({owner} owns it)" if owner else ""))
    for g in gaps[:2]:
        parts.append("we don't yet record " + lower_first(re.sub(r"^Data gap:\s*", "", str(g)).split(" (")[0]))
    if not parts:
        return None
    return "Here's what I found so far: " + join_words(parts) + "."


def assessment(top: str, confident: bool, causes: list[dict], capability: str | None = None, first: bool = False) -> str:
    """first=True when the message already opens with 'Thanks for raising this', so it doesn't thank twice."""
    thanks = "" if first else "Thanks, that helps. "
    if top == "bug":
        alts = [CAUSE_SHORT.get(c["id"], lower_first(c.get("label", ""))) for c in causes[:2] if c.get("score", 0) > -3]
        s = thanks + "It sounds like something isn't working as it should"
        s += "." if confident else ", but I'm not sure yet what's causing it."
        if alts:
            s += f" It could be {join_words(alts, 'or')}."
        return s + " Before changing anything, I'll check the data, recent changes and the code, and come back to you with what I find."
    if top == "config":
        return (thanks + "This looks like a setting or process issue rather than a fault in the software. "
                "I'll check the configuration and come back to you.")
    if top == "enhancement":
        what = f" ({capability_words(capability)})" if capability else ""
        return thanks + f"This sounds like a change to something we already have{what}, so I'll treat it as an improvement."
    return thanks + "This sounds like something we don't have yet, so I'll treat it as a new feature request."


def reclassified(top: str) -> str:
    return {"config": "Update: I've looked into it, and this isn't a fault in the software after all.",
            "bug": "Update: having looked at the evidence, this does look like a fault in the software.",
            "enhancement": "Update: having looked into it, this is really a change to something we already have.",
            "feature": "Update: having looked into it, this is really a request for something new."}.get(top, "Update: I've revised my view after looking into it.")


NOT_SURE = ("I'm not sure how best to handle this one, so I've asked a product owner or engineer to take a look. "
            "I'll carry on as soon as they've decided.")
STUCK = "I've got stuck on this one, so I've passed it to a person to look at. I'll keep you posted."


def duplicate(parent: str) -> str:
    return (f"Someone has already reported this same problem (case {parent}), and it's being worked on. "
            "I've linked your report to it, so you'll get the same updates.")


# ----------------------------------------------------------------------------- bug path
def fix_failed(n: int, failed: str) -> str:
    nth = {1: "first", 2: "second", 3: "third"}.get(n, f"number {n}")
    tests = test_words(failed)
    what = f"it broke an existing check ({tests})" if tests else "the check I wrote didn't confirm it"
    return (f"My {nth} fix didn't work: {what}. That tells me my explanation was incomplete, so I'm going back "
            "to look again rather than just trying another quick fix.")


def fix_ready(cause: dict, signoff: bool) -> str:
    s = (f"I found the cause: {cause_plain(cause)}.\n\n"
         "I've written a fix and tested it: a check that showed the problem now passes, and all the existing "
         "checks still pass. An engineer will review it before it goes live")
    s += " (Compliance will sign it off too, because it touches a compliance rule)." if signoff else "."
    return s + " Once it's released, I'll check the numbers again and come back to you."


def fix_verified(date_iso: str, value, source: str | None) -> str:
    ref = SOURCE_WORDS.get(source, source) or "the figure you expected"
    return (f"The fix is now live. I've checked {day(date_iso)}: the dashboard now shows {money(value)}, which matches "
            f"the payment records. Does it match {ref} now?")


def escalated(why: str, told: str | None, found: bool) -> str:
    s = f"I wasn't able to solve this on my own: {why}. I've passed it to an engineer with everything I found"
    if told:
        s += f", including what you told me ({told})"
    s += ", so you won't need to explain it again." if not found else ", so nobody has to start from scratch."
    return s + " I'll keep you posted."


ESCALATION_WHY = {
    "no_playbook": "this is a part of the system I don't know well enough to investigate on my own",
    "no_repro_offline": "this is a part of the system I don't know well enough, and I couldn't make the problem happen in a test",
    "fixes_failed": "my fixes didn't pass the checks",
    "no_repro": "I couldn't make the problem happen in a test, so I can't be sure what's causing it",
    "unclear": "the evidence didn't point to one clear cause",
}


# ----------------------------------------------------------------------------- config / rules
def setting_words(key: str | None) -> str:
    k = str(key or "")
    m = re.match(r"calling_window_(end|start)\.(\w+)", k)
    if m:
        return f"{team(m.group(2))}'s calling {'end' if m.group(1) == 'end' else 'start'} time"
    m = re.match(r"dialer_pacing_ratio\.(\w+)", k)
    if m:
        return f"{team(m.group(1))}'s dialer speed (how many numbers it dials per agent)"
    return k.replace("_", " ") or "the setting"


def config_change(cause: dict, d: dict, approvers: str) -> str:
    if d.get("key") and d.get("proposed") is not None and d.get("current") is not None:
        action = f"change {setting_words(d['key'])} from {d['current']} to {d['proposed']}"
    else:
        action = lower_first(str(d.get("action", "")).replace("Runbook: ", ""))
    return (f"I found the cause: {cause_plain(cause)}. This is a setting, not a fault in the software, so no code change "
            f"is needed.\n\nWhat I suggest: {action}. {approvers[:1].upper() + approvers[1:]} need to approve it first, "
            "and I'll let you know once it's done.")


def working_as_designed(cause: dict, rule_text: str) -> str:
    rule = re.search(r"\bR-[A-Z]+-\d+\b", rule_text or "")
    owner = re.search(r"owner:\s*(\w+)", rule_text or "")
    who = ROLE_WORDS.get(owner.group(1), owner.group(1)) if owner else None
    s = f"Good news: nothing is broken. {cause_plain(cause)[:1].upper() + cause_plain(cause)[1:]}."
    if rule:
        s += f" This is set by rule {rule.group(0)}" + (f", which {who} owns" if who else "") + "."
    return s + ("\n\nIf your team still needs something different, for example calling customers later when they ask "
                "for it, that would be a change to the rule, and " + (who or "the rule owner") + " would need to agree to it.")


# ----------------------------------------------------------------------------- approvals and follow-up
def waiting_for_approval(approvers: str, kind: str) -> str:
    if kind == "prd->ticketing":
        return f"I've sent it to {approvers} for approval. Nothing will be built until it's approved."
    return f"I've sent this to {approvers} for approval. I'll carry on as soon as they decide."


def rejected(name: str, reason: str) -> str:
    return (f"{name} didn't approve this" + (f": \"{reason}\"" if reason else "") +
            ". Tell me what should change and I'll revise it.")


STAGING_OK = ("The change works in testing. The owner of that setting will now apply it to the live system "
              "(I never change the live system myself). I'll check it once it's done.")


def change_live(action: str) -> str:
    return f"The change is now live ({lower_first(action)}). Is the problem solved for you now?"


EXPLAIN_CONFIRM = ("Does that answer your question? If you still need a change, just say so and I'll raise it as a "
                   "request for Compliance to review.")


def delivered(original: str) -> str:
    return f"Everything for your request has now been delivered. Does it solve the problem you raised (\"{original}\")?"


REOPENED = "Thanks for letting me know. The result didn't hold up, so I've reopened this and I'm looking into it again."
CLOSED_THANKS = "Great, I'll close this now. Thanks for confirming!"
CLOSED = "I've closed this case."
PRD_APPROVED = ("Good news: this has been approved. I've created the engineering tasks, and I'll keep you updated as "
                "they're delivered.")


# ----------------------------------------------------------------------------- product requirements
def conflict_raised(who: str, old: str, new: str, deciders: str, paused: bool) -> str:
    return (f"Heads-up: {who} has added a requirement that conflicts with what was already agreed.\n"
            f"• Agreed: \"{old.rstrip('.')}\"\n• New: \"{new.rstrip('.')}\"\n\n"
            "I haven't changed or deleted anything that was agreed. "
            + ("I've paused the work that depends on it, and " if paused else "")
            + f"I've asked {deciders} to decide. I'll let you know the outcome.")


def conflict_resolved(statement: str, version) -> str:
    s = f"Update: the conflict has been resolved. The agreed requirement is now: \"{statement.rstrip('.')}\"."
    if version:
        s += f" I've updated the requirements to version {version}; the earlier versions are kept in the history."
    return s + " Paused work has restarted."


def activity_lines(activity: list[dict]) -> list[str]:
    out = []
    for a in activity:
        wrap, idle = a["wrap_min"] / a["shift_min"], a["idle_min"] / a["shift_min"]
        out.append(f"• {team(a['team'])}: about {a['calls_per_day']:.0f} calls a day per agent; {wrap:.0%} of the shift goes "
                   f"on wrap-up after calls, and agents are idle for {idle:.0%} of it.")
    return out


def prd_ready(version: int, chosen_names: list[str], n_options: int, ready: bool, blocking: list[str]) -> str:
    s = (f"Thanks, I have what I need. I've written up the requirements (version {version}).\n\n"
         f"My recommendation: {join_words(chosen_names)}. ")
    others = n_options - len(chosen_names)
    s += (f"I've also compared {others} other option{'s' if others != 1 else ''}, including doing nothing, "
          "and listed the edge cases and open questions. ")
    s += ("It's ready for the product owner to review." if ready else
          "Before it can be built, we still need: " + join_words(blocking) + ".")
    return s
