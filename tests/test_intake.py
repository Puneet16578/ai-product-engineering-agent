"""Conversational intake: the seven behaviours the AI must show while gathering information.

Understand intent, identify missing information, ask contextual follow-ups, challenge assumptions
and ambiguous statements, remember previous responses, avoid redundant questions, and decide when
enough has been collected, without following a fixed questionnaire.
"""
from app.llm import OfflineReasoner


def ai_msgs(p, cid):
    return [m["text"] for m in p.store.messages(cid) if m["role"] != "user"]


def facts(p, cid):
    st = p.store.get_case(cid)["state"]
    return {f["key"]: f["value"] for f in st["facts"] if not f.get("superseded_by")}


def pending(p, cid):
    return (p.store.get_case(cid)["state"].get("pending") or {})


# ---- understand intent: extraction reads what the user meant ---------------------------------
def test_negation_is_understood():
    f = OfflineReasoner().extract_facts("It's not lower, it's higher than finance.", "2026-12-12")
    assert f["direction"] == "higher"


def test_self_correction_inside_one_message():
    f = OfflineReasoner().extract_facts("Sorry, I meant it's higher, not lower.", "2026-12-12")
    assert f["direction"] == "higher" and f["_correction"]


def test_month_first_dates_and_negated_dates():
    o = OfflineReasoner()
    assert o.extract_facts("Total for December 11 is wrong", "2026-12-12")["date"] == "2026-12-11"
    assert o.extract_facts("11 Dec, not 10 Dec", "2026-12-12")["date"] == "2026-12-11"


def test_amount_not_confused_with_date():
    f = OfflineReasoner().extract_facts("I meant 11 Dec - it is 38,000 lower.", "2026-12-12")
    assert f["amount"] == 38000 and f["date"] == "2026-12-11"


# ---- identify missing information: a partial answer does not close the other question --------
def test_partial_answer_gets_a_follow_up_for_the_missing_piece(platform):
    p = platform
    cid = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    assert set(pending(p, cid)["unknowns"]) == {"metric_date", "expected"}
    p.post_message(cid, "priya", "It's for 11 Dec.")
    pend = pending(p, cid)
    assert pend.get("kind") == "question" and pend["unknowns"] == ["expected"]
    assert p.store.get_case(cid)["state"].get("pr") is None          # did not rush into a fix


def test_vague_answer_is_not_stored_as_the_fact(platform):
    p = platform
    cid = p.create_case("priya", "Collection dashboard total for 11 Dec is wrong.")
    p.post_message(cid, "priya", "it's just wrong, please check")
    assert "direction" not in facts(p, cid)
    assert pending(p, cid).get("kind") == "question"


# ---- contextual follow-ups --------------------------------------------------------------------
def test_question_refers_to_what_the_user_already_said(platform):
    p = platform
    cid = p.create_case("priya", "The dashboard total for yesterday doesn't match the bank statement.")
    last = ai_msgs(p, cid)[-1]
    assert "bank statement, finance report" not in last              # does not re-ask the source
    assert "the bank statement" in last and "higher or lower" in last


def test_clarification_request_is_explained_not_taken_as_an_answer(platform):
    p = platform
    cid = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    p.post_message(cid, "priya", "What do you mean by which number?")
    assert pending(p, cid).get("kind") == "question"                  # still waiting for the answer
    assert "I need this because" in ai_msgs(p, cid)[-1]
    assert all(a["answer"] is None for a in p.store.get_case(cid)["state"]["asked"])


def test_unknown_component_gathers_details_before_escalating(platform):
    p = platform
    cid = p.create_case("priya", "Payment links sent to customers are not opening.")
    assert pending(p, cid).get("kind") == "question"
    p.post_message(cid, "priya", "It shows an Error 404 page. Only some customers, since yesterday.")
    f = facts(p, cid)
    assert "404" in f["symptom"] and f["affected_scope"] == "some customers"
    assert p.store.get_case(cid)["stage"] == "escalated"


# ---- challenge assumptions and ambiguous statements ------------------------------------------
def test_sweeping_claim_is_challenged(platform):
    p = platform
    cid = p.create_case("priya", "The dashboard is always wrong, every day, for everyone.")
    msg = ai_msgs(p, cid)[-1]
    assert "check that rather than assume" in msg and "no errors" in msg


def test_claim_contradicting_the_data_is_challenged(platform):
    p = platform
    cid = p.create_case("priya", "Dashboard total for 11 Dec is wrong; it is higher than the finance report.")
    assert any("doesn't add up" in m and "lower by ₹38,000" in m for m in ai_msgs(p, cid))


# ---- remember previous responses --------------------------------------------------------------
def test_follow_up_summarises_what_is_already_known(platform):
    p = platform
    cid = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    p.post_message(cid, "priya", "It's for 11 Dec.")
    assert "Got it: you're looking at the figures for 11 Dec" in ai_msgs(p, cid)[-1]


def test_correction_after_intake_is_acknowledged_and_checked(platform):
    p = platform
    cid = p.create_case("priya", "Yesterday's collection dashboard total is 38,000 lower than the bank statement.")
    p.post_message(cid, "priya", "Sorry, I meant it's higher, not lower.")
    last = ai_msgs(p, cid)[-1]
    assert "from lower to higher" in last and "doesn't add up" in last
    assert facts(p, cid)["direction"] == "higher"


def test_reopen_still_works_after_closing(platform):
    p = platform
    cid = p.create_case("priya", "Yesterday's collection dashboard total is 38,000 lower than the bank statement.")
    p.merge_pr(cid, "dev")
    p.post_message(cid, "priya", "Yes, matches now")
    assert p.store.get_case(cid)["status"] == "closed"
    p.post_message(cid, "priya", "It's wrong again today")
    assert p.store.get_case(cid)["status"] != "closed"


# ---- no redundant questions; know when to stop -----------------------------------------------
def test_complete_report_asks_nothing(platform):
    p = platform
    cid = p.create_case("priya", "Yesterday's collection dashboard total is 38,000 lower than the bank statement.")
    assert p.store.get_case(cid)["state"]["asked"] == []


def test_follow_up_happens_once_then_proceeds_with_a_recorded_gap(platform):
    p = platform
    cid = p.create_case("priya", "Collection dashboard total for 11 Dec is wrong.")
    p.post_message(cid, "priya", "it's just wrong")
    p.post_message(cid, "priya", "please just look at it")
    st = p.store.get_case(cid)["state"]
    assert st["pending"]["kind"] != "question"                        # stopped asking
    assert len(st["asked"]) == 1 and st["asked"][0]["followups"] == 1 # one question, one follow-up
    assert any("proceeding without it" in a for a in st["assumptions"])


def test_dont_know_is_accepted_without_re_asking(platform):
    p = platform
    cid = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    p.post_message(cid, "priya", "I don't know, my manager told me")
    st = p.store.get_case(cid)["state"]
    assert (st.get("pending") or {}).get("kind") != "question" and len(st["asked"]) == 2


def test_escalation_says_why_and_repeats_what_the_user_said(platform):
    p = platform
    cid = p.create_case("priya", "Payment links sent to customers are not opening.")
    p.post_message(cid, "priya", "It shows an Error 404 page. Only some customers, since yesterday.")
    msg = ai_msgs(p, cid)[-1]
    assert "don't know well enough" in msg and "couldn't make the problem happen" in msg and "404" in msg and "some customers" in msg
    assert "fix attempts" not in msg                                   # none were made, so none are claimed
    report = open(p.store.get_case(cid)["state"]["escalation_report"], encoding="utf-8").read()
    assert "## What the requester reported" in report and "Error 404" in report
