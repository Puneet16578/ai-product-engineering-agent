"""The five mandatory scenarios, end to end, plus failure / override behaviour."""
import json


def kinds(p, cid):
    return [e["kind"] for e in p.store.events(cid)]


def test_s1_ambiguous_bug_investigated_fixed_verified(platform):
    p = platform
    cid = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    c = p.store.get_case(cid)
    assert c["state"]["pending"]["kind"] == "question"
    assert "browser" not in [a["unknown_id"] for a in c["state"]["asked"]]       # no low-value questions
    assert "recent_change" not in [a["unknown_id"] for a in c["state"]["asked"]]  # answered by a tool instead
    p.post_message(cid, "priya", "Yesterday's total is about 38,000 lower than the bank statement.")
    c = p.store.get_case(cid)
    assert c["state"]["confirmed_cause"]["id"] == "tz_boundary"
    assert c["state"]["pr"]["pr"].startswith("PR-")
    last = c["state"]["fix"]["attempts"][-1]
    assert last["repro_failed_on_base"] and last["repro_passed_with_fix"] and last["suite_green"]
    assert c["state"]["pending"]["kind"] == "merge"
    p.merge_pr(cid, "dev")
    assert p.store.get_case(cid)["state"]["pending"]["kind"] == "confirmation"
    p.post_message(cid, "priya", "Yes, matches the bank statement now")
    c = p.store.get_case(cid)
    assert c["status"] == "closed" and c["stage"] == "closed"


def test_s1_requester_cannot_merge(platform):
    import pytest
    from app.platform import PlatformError
    cid = platform.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    platform.post_message(cid, "priya", "Yesterday's total is about 38,000 lower than the bank statement.")
    with pytest.raises(PlatformError):
        platform.merge_pr(cid, "priya")


def test_s2_ambiguous_requirement_to_prd_without_unsupported_assumptions(platform):
    p = platform
    cid = p.create_case("meera", "We need AI to improve agent productivity.")
    c = p.store.get_case(cid)
    assert c["top_type"] == "feature" and c["stage"] == "prd"
    assert any(e["field"] == "_solution" for e in p.ledger(cid))   # "use AI" recorded as a proposed solution
    assert any(f["source"] == "tool:agent_activity" for f in c["state"]["facts"])   # grounded in data before asking
    # One question at a time: problem, then metric and target, then scope.
    asked = []
    for reply in ("Team B agents sit idle between calls, so fewer customers are reached and overdue amounts grow.",
                  "Calls per hour matters most, target 15% up.", "Both teams, this quarter."):
        asked.append(p.store.messages(cid)[-1]["text"])
        p.post_message(cid, "meera", reply)
    assert len(asked) == 3 and "which problem" in asked[0].lower()
    c = p.store.get_case(cid)
    prd = c["state"]["prd"]
    assert prd["chosen"].startswith("O2")                                   # follows the stated problem (idle time)
    assert all(not str(m["target"]).startswith("-30") for m in prd["metrics"])  # no invented targets
    assert prd and any("pacing" in o["name"].lower() for o in prd["options"])   # non-AI option considered
    assert c["state"]["pending"]["kind"] == "approval"
    assert any("Assumes" in a for a in c["state"]["assumptions"])                 # assumptions are labelled
    import pytest
    from app.platform import PlatformError
    with pytest.raises(PlatformError):
        p.decide_approval(c["state"]["pending"]["approval_id"], "priya", True)    # wrong role
    p.decide_approval(c["state"]["pending"]["approval_id"], "arjun", True, "go")
    assert p.store.all("SELECT * FROM tickets WHERE case_id=?", (cid,))
    assert all(e["status"] == "agreed" for e in p.ledger(cid) if e["field"] != "_solution")


def test_s3_initial_bug_reclassified_as_intended_restriction(platform):
    p = platform
    cid = p.create_case("rahul", "The system is not allowing agents to call customers after 7 PM. Please fix this.")
    c = p.store.get_case(cid)
    hist = [h["to"] for h in c["state"]["classification_history"]]
    assert hist[0] == "bug" and hist[-1] == "config"
    assert c["state"]["confirmed_cause"]["id"] == "calling_window_rule"
    assert "reclassified_after_evidence" in kinds(p, cid)
    assert c["state"]["asked"] == []          # looked before asking
    assert c["state"]["pending"]["kind"] == "confirmation"
    assert c["state"]["pr"] is None           # no code change for intended behaviour


def test_s3_variant_team_window_is_config_issue_needing_approvals(make_platform):
    p = make_platform({"config": {"calling_window_end.team_a": "18:00"},
                       "rules": [["R-CALL-02", "Team A product allows calls until 19:00", "dialer", "team_a",
                                  "08:00", "19:00", "internal policy", "compliance", "2026-01-01"]]})
    cid = p.create_case("rahul", "The system is not allowing agents to call customers after 6 PM. Please fix this.")
    c = p.store.get_case(cid)
    assert c["state"]["confirmed_cause"]["id"] == "team_window_misconfigured"
    apr = c["state"]["pending"]
    assert apr["kind"] == "approval"
    roles = json.loads(p.store.one("SELECT required_roles FROM approvals WHERE id=?", (apr["approval_id"],))["required_roles"])
    assert ["compliance", "admin"] in roles     # regulatory key needs Compliance too


def test_s4_conflict_freezes_and_never_overwrites(platform):
    p = platform
    cid = p.create_case("ops_head", "We need an option to download reports with full customer phone numbers.")
    p.post_message(cid, "ops_head", "Daily payments report used by ops leads.")
    p.decide_approval(p.store.get_case(cid)["state"]["pending"]["approval_id"], "arjun", True)
    agreed = [e for e in p.ledger(cid) if e["field"] == "customer_phone"][0]
    assert agreed["status"] == "agreed"
    r = p.add_requirement(cid, "kavya", "Exports must mask customer phone numbers.")
    assert r["conflict"] and agreed["id"] in r["disputed"] and r["held_tickets"]
    assert p.prd_view(cid)["conflict_banner"]
    p.resolve_conflict(r["approval"], "arjun", "compromise", "Mask by default; full only for authorised roles")
    assert p.store.one("SELECT status FROM ledger WHERE id=?", (agreed["id"],))["status"] == "disputed"  # still needs compliance
    out = p.resolve_conflict(r["approval"], "kavya", "compromise")
    old = p.store.one("SELECT * FROM ledger WHERE id=?", (agreed["id"],))
    assert old["status"] == "superseded" and old["superseded_by"] == out["winner"]
    assert old["statement"] == agreed["statement"]           # nothing deleted or rewritten
    assert p.store.get_case(cid)["state"]["prd"]["version"] == 2


def test_s5_failed_fix_revisits_hypothesis_then_succeeds(platform):
    p = platform
    cid = p.create_case("priya", "Collection dashboard total for 9 Dec is wrong.")
    p.post_message(cid, "priya", "It is higher than the finance report by 15,000; reversed payments seem included.")
    c = p.store.get_case(cid)
    att = c["state"]["fix"]["attempts"]
    assert att[0]["outcome"] == "contradicts" and "partial_refund" in " ".join(att[0]["failed_tests"])
    assert att[-1]["outcome"] == "green"
    assert "hypothesis_refuted" in kinds(p, cid)
    trans = [(e["payload"]["from"], e["payload"]["to"]) for e in p.store.events(cid) if e["kind"] == "transition"]
    assert ("fix", "investigate") in trans            # went back, not a blind retry
    assert c["state"]["pr"]


def test_s5_escalates_when_budget_exhausted(platform):
    p = platform
    p.inject_failure("fixer", "sabotage")
    cid = p.create_case("priya", "Collection dashboard total for 9 Dec is wrong.")
    p.post_message(cid, "priya", "It is higher than the finance report by 15,000.")
    c = p.store.get_case(cid)
    assert c["stage"] == "escalated" and c["state"]["pr"] is None
    assert len(c["state"]["fix"]["attempts"]) == 3
    report = open(c["state"]["escalation_report"], encoding="utf-8").read()
    assert "Hypotheses" in report and "Fix attempts" in report


def test_human_override_is_logged_as_feedback(platform):
    p = platform
    cid = p.create_case("rahul", "The system is not allowing agents to call customers after 7 PM. Please fix this.")
    p.override(cid, "arjun", "enhancement", "Ops wants a later window for consenting customers")
    c = p.store.get_case(cid)
    assert c["top_type"] == "enhancement" and c["stage"] == "prd"
    fb = p.store.all("SELECT * FROM feedback WHERE case_id=?", (cid,))
    assert fb and fb[0]["ai_value"] == "config" and fb[0]["human_value"] == "enhancement"


def test_duplicate_linked_to_open_case(platform):
    p = platform
    a = p.create_case("priya", "The collection dashboard is showing incorrect numbers for yesterday")
    b = p.create_case("rahul", "Collection dashboard is showing incorrect numbers for yesterday")
    cb = p.store.get_case(b)
    assert cb["relation"] == "duplicate" and cb["parent_id"] == a


def test_crash_resume_from_checkpoint(platform, tmp_path):
    from app.config import Settings
    from app.platform import Platform
    cid = platform.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    platform.store.con.close()                               # simulate process death
    p2 = Platform(Settings(platform.settings.runtime))      # new process, same storage
    p2.post_message(cid, "priya", "Yesterday's total is about 38,000 lower than the bank statement.")
    assert p2.store.get_case(cid)["state"]["pr"]


def test_follow_up_reminds_then_escalates(platform):
    p = platform
    cid = p.create_case("meera", "We need AI to improve agent productivity.")
    a1 = p.tick(advance_hours=100)
    a2 = p.tick(advance_hours=100)
    assert any(x["action"] == "reminded" for x in a1) and any(x["action"] == "escalated" for x in a2)


def test_s5_engineer_extends_budget_after_escalation_and_agent_recovers(platform):
    p = platform
    p.inject_failure("fixer", "sabotage")                 # every patch is a no-op: all attempts fail
    cid = p.create_case("priya", "Collection dashboard total for 9 Dec is wrong.")
    p.post_message(cid, "priya", "It is higher than the finance report by 15,000; reversed payments seem included.")
    assert p.store.get_case(cid)["stage"] == "escalated"
    p.inject_failure("fixer", None)
    p.extend_budget(cid, "dev")
    c = p.store.get_case(cid)
    outcomes = [a["outcome"] for a in c["state"]["fix"]["attempts"]]
    assert c["stage"] == "follow_up" and c["state"]["pending"]["kind"] == "merge"
    assert outcomes == ["contradicts", "green"]          # revisits the hypothesis, then fixes it
    assert not c["state"]["flags"].get("human_extended")
