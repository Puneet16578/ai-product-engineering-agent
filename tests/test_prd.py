"""Product requirement management for requests without a hand-written template.

Each test maps to one of the required capabilities. Offline (catalogue + tools); the model's extra
alternatives are tested with a scripted double.
"""
import re

import pytest

from app.llm import ClaudeLLM, OfflineReasoner

ANSWERS = {
    "used to work": "We don't have this today.",
    "what problem would this solve": "Customers hang up when the agent doesn't speak their language; about 1 in 5 calls.",
    "who would use it": "Hindi, Marathi and English speaking agents, and the customers they call.",
    "how will we know it worked": "Hang-ups on first call down from 20% to 8% by Q2.",
}


def converse(p, user, text, answers=ANSWERS, weak=None):
    cid = p.create_case(user, text)
    asked = []
    for _ in range(8):
        if (p.store.get_case(cid)["state"].get("pending") or {}).get("kind") != "question":
            break
        q = [m["text"] for m in p.store.messages(cid) if m["role"] == "assistant"][-1]
        key = next((k for k in answers if k in q.lower()), None)
        a = (weak or {}).pop(key, None) if weak and key in weak else answers.get(key, "I don't know.")
        asked.append((q, a))
        p.post_message(cid, user, a)
    return p.store.get_case(cid), asked


def test_business_problem_users_and_outcome_are_discovered_one_at_a_time(platform):
    c, asked = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.")
    prd = c["state"]["prd"]
    assert all(q.count("\n- ") <= 1 for q, _ in asked)                      # one question per turn
    assert "1 in 5 calls" in prd["problem"] and "agents" in prd["users"]
    assert prd["metrics"][0]["baseline"] == "20%" and prd["metrics"][0]["target"] == "8%" and prd["metrics"][0]["by"] == "by Q2"


def test_request_is_recorded_as_a_proposed_solution_and_challenged(platform):
    c, asked = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.")
    assert "one possible solution" in asked[0][0] or "problem behind it" in asked[0][0]
    prd = c["state"]["prd"]
    assert "names a solution" in prd["challenge"] and "1 in 5 calls" in prd["challenge"]


def test_weak_answers_are_challenged_not_written_into_the_prd(platform):
    c, asked = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.",
                        weak={"what problem would this solve": "We don't have this today."})
    follow = next(q for q, _ in asked[1:] if "what problem" in q.lower())
    assert "doesn't exist yet, but not what goes wrong" in follow
    assert "1 in 5 calls" in c["state"]["prd"]["problem"]


def test_outcome_without_a_number_is_challenged(platform):
    _, asked = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.",
                        weak={"how will we know it worked": "40 agents in Pune."})
    assert any("not which number should change" in q for q, _ in asked)


def test_existing_capabilities_dependencies_and_data_are_found_by_tools(platform):
    c, _ = converse(platform, "ops_head", "Add a team filter to the collection dashboard.",
                    {"what problem would this solve": "Team leads waste 15 minutes every morning working out their own numbers.",
                     "who would use it": "8 team leads.", "how will we know it worked": "Morning check down to under 2 minutes."})
    prd = c["state"]["prd"]
    assert any("Collections dashboard" in x for x in prd["existing_capabilities"])
    assert any("payments.team" in x for x in prd["dependencies"]) and any("dashboard.py" in x for x in prd["dependencies"])
    assert prd["chosen"].startswith("O2 (extend existing)")
    tools = {r["tool"] for r in platform.store.all("SELECT tool FROM tool_calls WHERE case_id=?", (c["id"],))}
    assert {"knowledge_search", "code_search", "read_rules", "query_db"} <= tools


def test_enhancement_is_not_asked_bug_questions(platform):
    _, asked = converse(platform, "ops_head", "Add a team filter to the collection dashboard.")
    assert not any("looks wrong" in q or "higher or lower" in q for q, _ in asked)


def test_missing_data_blocks_readiness_and_becomes_a_requirement(platform):
    c, _ = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.")
    prd = c["state"]["prd"]
    assert not prd["ready"] and any("no language field" in b for b in prd["blocking"])
    assert any(r["statement"].startswith("Add a language field") for r in prd["requirements"])
    assert prd["chosen"].startswith("Close the data gap first")


@pytest.mark.parametrize("text,alt", [
    ("Can we get a mobile app for field agents?", "Mobile-friendly web form"),
    ("We'd love a leaderboard so agents can see who collected the most this week.", "Team-level weekly summary"),
    ("We want customers to be able to pay through UPI autopay directly from the reminder.", "Payment link in the reminder"),
])
def test_alternatives_include_a_lighter_option_and_doing_nothing(platform, text, alt):
    c, _ = converse(platform, "ops_head", text)
    names = [o["name"] for o in c["state"]["prd"]["options"]]
    assert names[0].startswith("As requested") and any(alt in n for n in names) and names[-1].startswith("Do nothing")


def test_edge_cases_and_open_questions_reflect_the_domain(platform):
    c, _ = converse(platform, "ops_head", "We'd love a leaderboard so agents can see who collected the most this week.")
    prd = c["state"]["prd"]
    assert any("fair practices" in e for e in prd["edge_cases"]) and any("reversed payments" in e for e in prd["edge_cases"])
    assert any("Product owner to choose" in q for q in prd["open_questions"])


def test_prd_is_structured_with_acceptance_criteria_and_written_to_markdown(platform):
    c, _ = converse(platform, "ops_head", "Can we get a mobile app for field agents?",
                    {"what problem would this solve": "Field agents log visits on paper and we see them 2 days late.",
                     "who would use it": "40 field agents and their team leads.",
                     "how will we know it worked": "Missed follow-ups down from 30% to 10% within 3 months."})
    prd = c["state"]["prd"]
    assert prd["requirements"][0]["statement"].startswith("Provide a mobile app for field agents, so that")
    assert prd["requirements"][0]["acceptance"][0].startswith("Given 40 field agents")
    md = open(prd["path"], encoding="utf-8").read()
    for n in range(1, 13):
        assert re.search(rf"^## {n}\. ", md, re.M), n
    assert "- [ ] " in md and "## Readiness" in md
    assert any("visit records" in b for b in prd["blocking"])          # the problem mentions visits; no data exists


def test_model_alternatives_must_rest_on_a_gathered_fact(platform):
    class Ideas(ClaudeLLM):
        def __init__(self):
            self.off, self.store = OfflineReasoner(), None

        def extract_facts(self, text, today, case_id=None):
            return self.off.extract_facts(text, today)

        def classify_request(self, text, case_id=None):
            return None

        def phrase_question(self, case_id, question, context):
            return question

        def prd_ideas(self, case_id, brief, facts):
            assert "data_gap:language" in facts
            return {"alternatives": [{"name": "Agents self-tag languages", "impact": "closes the gap", "effort": "S",
                                      "risk": "stale tags", "basis": "data_gap:language"},
                                     {"name": "Buy a vendor CRM", "impact": "?", "effort": "L", "risk": "?", "basis": "vendor_catalogue"}],
                    "edge_cases": [{"text": "customer speaks two languages", "basis": "business_problem"}],
                    "acceptance": ["Given a Marathi customer, when assigned, then a Marathi agent gets the account", "not gherkin"]}
    platform.llm = Ideas()
    c, _ = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.")
    prd = c["state"]["prd"]
    names = [o["name"] for o in prd["options"]]
    assert "Agents self-tag languages" in names and "Buy a vendor CRM" not in names      # ungrounded idea dropped
    assert names[-1].startswith("Do nothing") and any(f"O{len(names) - 1}" in q for q in prd["open_questions"])
    assert "customer speaks two languages" in prd["edge_cases"]
    assert prd["requirements"][0]["acceptance"][0].startswith("Given a Marathi customer")
