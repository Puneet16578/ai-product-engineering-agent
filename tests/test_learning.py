"""Hybrid mode (model only where needed) and learning (offline reuses approved model work)."""
import json

from app.llm import HybridLLM, OfflineReasoner
from app.tools import reset_deployed
from tests.test_investigation import ACCEPT, GOOD_REPRO, EXPORT, ScriptedLLM, run_case


class NoHTTP:
    def post(self, *a, **k):
        raise AssertionError("hybrid mode must not call the model for this step")


def hybrid(platform):
    llm = HybridLLM.__new__(HybridLLM)          # skip __init__: no CLI sign-in in tests
    llm.settings, llm.store, llm.key, llm.http, llm.off = platform.settings, platform.store, "k", NoHTTP(), OfflineReasoner()
    return llm


# ---- hybrid ---------------------------------------------------------------------------------
def test_hybrid_answers_routine_steps_offline_without_model_calls(platform):
    llm = hybrid(platform)
    assert llm.extract_facts("Yesterday's dashboard is 38,000 lower than the bank statement", "2026-12-12")["amount"] == 38000
    assert llm.classify_request("Can we get a mobile app?") is None
    assert llm.phrase_question("c", "Which date?", "ctx") == "Which date?"
    assert llm.retag is False


def test_hybrid_is_the_default_with_an_endpoint(monkeypatch, tmp_path):
    from app.config import Settings
    monkeypatch.delenv("LLM_MODE", raising=False)
    monkeypatch.setenv("AZURE_AI_ENDPOINT", "https://example.invalid")
    s = Settings(tmp_path / "rt")
    assert s.llm_mode == "hybrid" and s.model_large == "gpt-oss-120b" and s.model_small == "gpt-4.1-mini"


def test_hybrid_skips_model_retagging_on_a_playbook_case(platform):
    platform.llm = hybrid(platform)            # any model call would raise in NoHTTP
    cid = platform.create_case("priya", "Yesterday's collection dashboard total is 38,000 lower than the bank statement.")
    c = platform.store.get_case(cid)
    assert c["state"]["confirmed_cause"]["id"] == "tz_boundary" and c["state"].get("pr")


# ---- learning from a merged fix ---------------------------------------------------------------
def fix_and_merge(platform):
    platform.llm = ScriptedLLM(GOOD_REPRO, [ACCEPT, ACCEPT])
    c = run_case(platform)
    platform.signoff_pr(c["id"], "kavya")
    platform.merge_pr(c["id"], "dev")
    platform.llm = OfflineReasoner()
    return c["id"]


def test_merged_model_fix_is_saved_as_learned_fix(platform):
    cid = fix_and_merge(platform)
    row = platform.store.one("SELECT * FROM knowledge WHERE kind='learned_fix'")
    meta = json.loads(row["meta"])
    assert row["id"] == f"LF-{cid}" and meta["file"] == "collections_app/reports.py"
    assert meta["approved_by"] == "dev" and meta["signed_off_by"] == "kavya" and "def test_" in meta["repro_test"]


def test_offline_reuses_learned_fix_when_the_bug_comes_back(platform):
    src = fix_and_merge(platform)
    reset_deployed(platform.settings)                       # regression: the old code is back
    c = run_case(platform, "priya", "The payments CSV export shows full customer phone numbers.", "Today. They should be masked.")
    st = c["state"]
    assert st["learned_fix"]["source_case"] == src and st["fix"]["attempts"][-1]["outcome"] == "green"
    assert st["fix"]["attempts"][-1]["hypothesis"].startswith(f"Learned from {src}")
    assert st.get("pr") and platform.store.one("SELECT COUNT(*) n FROM llm_calls")["n"] == 0


def test_learned_fix_is_not_used_when_its_test_passes(platform, monkeypatch):
    fix_and_merge(platform)                                 # deployed code is fixed now
    monkeypatch.setattr(platform, "_similar", lambda *a, **k: {"cases": []})     # not a duplicate
    c = run_case(platform, "priya", "The payments CSV export shows full customer phone numbers.", "Today. They should be masked.")
    st = c["state"]
    assert not st.get("reproduced") and any("does not apply" in a for a in st["repro_attempts"])
    assert c["stage"] == "escalated"


def test_learned_fix_is_not_used_for_an_unrelated_report(platform):
    fix_and_merge(platform)
    c = run_case(platform, "rahul", "The dialer hangs up calls after 10 seconds, it never did this before.", "It used to work.")
    assert not c["state"].get("learned_fix") and c["stage"] == "escalated"


def test_playbook_fixes_are_not_duplicated_into_learned_fixes(platform):
    cid = platform.create_case("priya", "Yesterday's collection dashboard total is 38,000 lower than the bank statement.")
    platform.merge_pr(cid, "dev")
    assert platform.store.one("SELECT COUNT(*) n FROM knowledge WHERE kind='learned_fix'")["n"] == 0


# ---- learning from an approved PRD ------------------------------------------------------------
def test_approved_model_prd_ideas_are_reused_offline(platform, make_platform):
    from tests.test_prd import converse, ANSWERS

    class Ideas(ScriptedLLM):
        def __init__(self):
            super().__init__(GOOD_REPRO, [])

        def prd_ideas(self, case_id, brief, facts):
            return {"alternatives": [{"name": "Agents self-tag languages", "impact": "closes the data gap", "effort": "S",
                                      "risk": "stale tags", "basis": "data_gap:language"}],
                    "edge_cases": [{"text": "customer speaks two languages", "basis": "business_problem"}], "acceptance": []}
    platform.llm = Ideas()
    c, _ = converse(platform, "meera", "Need a feature to auto-assign overdue accounts to agents based on language.")
    platform.decide_approval(c["state"]["pending"]["approval_id"], "arjun", True)
    assert platform.store.one("SELECT COUNT(*) n FROM knowledge WHERE kind='learned_prd'")["n"] == 1

    platform.llm = OfflineReasoner()
    c2, _ = converse(platform, "meera", "Can calls be routed to agents who speak the customer's language?", ANSWERS)
    prd = c2["state"]["prd"]
    learned = [o for o in prd["options"] if o.get("source") == "learned"]
    assert learned and learned[0]["name"] == "Agents self-tag languages" and c["id"] in learned[0]["deps"]
    assert "customer speaks two languages" in prd["edge_cases"] and prd["options"][-1]["name"].startswith("Do nothing")
