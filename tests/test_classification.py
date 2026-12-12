"""Five request categories: bug, feature, enhancement, config/operational, duplicate.

Phrasings here are not the eval-set wordings; they pin the routing rules found while
probing the classifier with fresh requests."""
import pytest

from app import classifier as clf, knowledge as kb


def outcome(p, user, text, answer="I don't know."):
    cid = p.create_case(user, text)
    for _ in range(4):
        st = p.store.get_case(cid)["state"]
        if (st.get("pending") or {}).get("kind") != "question":
            break
        p.post_message(cid, user, answer)
    c = p.store.get_case(cid)
    return ("duplicate" if c["relation"] == "duplicate" else c["top_type"]), c


@pytest.mark.parametrize("user,text,answer,expected", [
    ("ops_head", "Can we get a mobile app for field agents?", None, "feature"),
    ("ops_head", "Could we have a way for customers to reschedule their EMI themselves?", "We don't have this today.", "feature"),
    ("ops_head", "Add a team filter to the collection dashboard.", None, "enhancement"),
    ("meera", "Can the dashboard show a weekly view in addition to daily?", None, "enhancement"),
    ("ops_head", "Make the CSV export include the customer's city too.", None, "enhancement"),
    ("rahul", "The dialer hangs up calls after 10 seconds, it never did this before.", "It used to work fine.", "bug"),
    ("priya", "Agents can't log in to the dialer this morning.", "It used to work yesterday.", "bug"),
    ("rahul", "Team B agents are waiting too long between calls on the dialer.", None, "config"),
    ("meera", "Please change the dialer pacing ratio for team B to 2.5.", None, "config"),
])
def test_category(platform, user, text, answer, expected):
    got, c = outcome(platform, user, text, answer or "I don't know.")
    assert got == expected, (got, c["state"]["type_shares"])


def test_request_is_not_run_through_bug_evaluators(platform):
    """The sandbox data has a real dashboard bug; a request for a new view must not 'find' it."""
    _, c = outcome(platform, "meera", "Can the dashboard show a weekly view in addition to daily?")
    assert c["state"]["causes"] == [] and c["stage"] == "prd"


def test_no_evidence_asks_how_to_route_instead_of_defaulting_to_bug(platform):
    cid = platform.create_case("ops_head", "Hindi voice bots for reminders.")
    msg = [m["text"] for m in platform.store.messages(cid) if m["role"] == "assistant"][-1]
    assert "used to work" in msg and "already have" in msg and "don't have today" in msg
    platform.post_message(cid, "ops_head", "We don't have anything like this, it would be new.")
    assert platform.store.get_case(cid)["top_type"] == "feature"


def test_dialer_symptom_unrelated_to_timing_is_not_forced_into_calling_window():
    t = "The dialer hangs up calls after 10 seconds"
    assert kb.causes_for("dialer", t) == []
    assert [c["id"] for c in kb.causes_for("dialer", "cannot call after 7 PM")][0] == "calling_window_rule"


def test_cue_and_malfunction_detection():
    assert clf.is_request("Could we have a leaderboard?")
    assert not clf.is_request("Monthly total doesn't add up, can we get it fixed")        # 'add up' is not 'add a'
    assert not clf.is_request("Payment links are not opening, we need this sorted")       # malfunction wins
    assert any("malfunction" in t["text"] for t in clf.text_tags("links are not opening"))
    assert not clf.text_tags("we don't have this today")


@pytest.mark.parametrize("old,new", [
    ("Customers are not receiving WhatsApp messages.", "WhatsApp reminders are not reaching our customers."),
    ("The collection dashboard is showing incorrect numbers for yesterday", "Yesterday's dashboard numbers are off."),
])
def test_paraphrased_duplicate_is_detected(platform, old, new):
    platform.create_case("priya", old)
    got, _ = outcome(platform, "rahul", new)
    assert got == "duplicate"


def test_different_request_on_same_screen_is_not_a_duplicate(platform):
    platform.create_case("priya", "The collection dashboard is showing incorrect numbers for yesterday")
    got, _ = outcome(platform, "meera", "Can the dashboard show a weekly view in addition to daily?")
    assert got == "enhancement"


# ---- model vote (Azure/Anthropic modes) -------------------------------------------------------
def _with_vote(platform, monkeypatch, vote):
    monkeypatch.setattr(platform.llm, "classify_request", lambda text, case_id=None: vote)


def test_model_vote_routes_unworded_request(platform, monkeypatch):
    _with_vote(platform, monkeypatch, {"type": "enhancement", "malfunction_reported": False,
                                       "quote": "shorter and friendlier"})
    got, c = outcome(platform, "meera", "Could the WhatsApp template be shorter and friendlier?")
    assert got == "enhancement" and c["state"]["causes"] == []


def test_model_vote_cannot_override_catalogued_symptom(platform, monkeypatch):
    _with_vote(platform, monkeypatch, {"type": "enhancement", "malfunction_reported": False, "quote": "waiting too long"})
    got, c = outcome(platform, "rahul", "Team B agents are waiting too long between calls on the dialer.")
    assert got == "config"
    assert any(e["kind"] == "llm_type_vote_ignored" for e in platform.store.events(c["id"]))


def test_model_vote_with_invented_quote_is_rejected():
    from app.llm import ClaudeLLM

    class Fake(ClaudeLLM):
        def __init__(self):
            self.store = None

        def _json(self, *a, **k):
            return {"type": "feature", "malfunction_reported": False, "quote": "build a new module"}
    assert Fake().classify_request("The dashboard total is wrong") is None
