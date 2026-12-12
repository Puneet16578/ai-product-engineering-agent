"""Investigation of issues with no playbook, and the guards around test-validated fixes.

The model is replaced by a scripted double, so these run offline; the live behaviour on Azure is
recorded in docs/LIMITATIONS.md. The test runner, gateway, workspace and merge are all real.
"""
import pytest

from app.llm import ClaudeLLM, OfflineReasoner
from app.tools import run_tests, workspace_prepare, workspace_write

EXPORT = "Customer phone numbers show unmasked in the CSV export for team leads."
ANSWER = "Since today, everyone in team leads. They should be masked."
GOOD_REPRO = '''import csv, io
from collections_app import reports


def test_phone_masked_by_default():
    out = reports.export_csv([{"ts": "t", "amount": 1, "agent_id": "a", "team": "x", "customer_phone": "9876543210"}])
    row = next(csv.DictReader(io.StringIO(out)))
    assert row["customer_phone"] == "98******10"
'''
WRONG_SYMPTOM_REPRO = '''from collections_app import reports


def test_short_numbers_fully_masked():      # a real defect, but not the one reported
    assert reports.mask_phone("1234") == "****"
'''
FIX = {"hypothesis": "export_csv masks only when asked; R-EXPORT-01 requires masking by default.",
       "old": "def export_csv(rows: list[dict], mask: bool = False) -> str:",
       "new": "def export_csv(rows: list[dict], mask: bool = True) -> str:", "repro_test": "ignored"}


class ScriptedLLM(ClaudeLLM):
    """Offline facts; scripted diagnosis, review verdicts and patch."""

    def __init__(self, repro, verdicts, patch=FIX):
        self.off, self.store = OfflineReasoner(), None
        self.repro, self.verdicts, self.patch = repro, list(verdicts), patch
        self.calls = []

    def extract_facts(self, text, today, case_id=None):
        return self.off.extract_facts(text, today)

    def classify_request(self, text, case_id=None):
        return None

    def phrase_question(self, case_id, question, context):
        return question

    def diagnose(self, cid, report, path, source, obs, feedback=None):
        self.calls.append(("diagnose", path, feedback))
        return {"hypothesis": "export_csv does not mask by default", "repro_test": self.repro}

    def check_repro(self, cid, report, rules, hyp, test, failure=""):
        self.calls.append(("check", failure))
        v = self.verdicts.pop(0) if self.verdicts else self.verdicts_default
        return dict(v)

    verdicts_default = {"shows_reported_problem": False, "rule_verdicts": [], "reason": "no"}

    def propose_patch(self, cid, src, cause, failure, path="collections_app/dashboard.py", repro=None):
        self.calls.append(("patch", path, bool(repro)))
        return dict(self.patch)


ACCEPT = {"shows_reported_problem": True, "rule_verdicts": [{"rule_id": "R-EXPORT-01", "test_expectation": "enforces_rule"}],
          "reason": "same symptom"}


def run_case(p, user="rahul", text=EXPORT, answer=ANSWER):
    cid = p.create_case(user, text)
    for _ in range(3):
        if (p.store.get_case(cid)["state"].get("pending") or {}).get("kind") != "question":
            break
        p.post_message(cid, user, answer)
    return p.store.get_case(cid)


def tools_used(p, cid):
    return {r["tool"] for r in p.store.all("SELECT tool FROM tool_calls WHERE case_id=?", (cid,))}


# ---- investigation through the authorised integrations, without a playbook ------------------
def test_offline_investigates_docs_code_logs_and_db_before_escalating(platform):
    c = run_case(platform)
    st = c["state"]
    assert {"read_rules", "knowledge_search", "code_search", "read_source", "search_logs", "query_db"} <= tools_used(platform, c["id"])
    assert "R-EXPORT-01" in " ".join(st["investigation_notes"]) and st["target_file"] == "collections_app/reports.py"
    assert c["stage"] == "escalated"
    report = open(st["escalation_report"], encoding="utf-8").read()
    assert "## Investigation findings" in report and "reports.py" in report


def test_expected_behaviour_comes_from_the_user_or_the_documented_rule(platform, make_platform):
    st = run_case(platform)["state"]
    assert st["bug_statement"]["expected"] == "User: should be masked"
    st2 = run_case(make_platform(), text=EXPORT, answer="Since today, everyone in team leads.")["state"]
    assert "Phones must be masked" in st2["bug_statement"]["expected"]


def test_unknown_area_says_it_found_no_code_instead_of_guessing(platform):
    st = run_case(platform, "priya", "Payment links sent to customers are not opening.", "Error 404 page, since yesterday.")["state"]
    assert "target_file" not in st and "Could not locate the code for this behaviour" in st["assumptions"]


# ---- reproduce -> fix -> tests -> PR, with an independent review of the reproduction --------
def test_reproduced_issue_is_fixed_tested_and_raised_as_pr(platform):
    platform.llm = ScriptedLLM(GOOD_REPRO, [ACCEPT, ACCEPT])
    c = run_case(platform)
    st = c["state"]
    assert st["reproduced"] and st["confirmed_cause"]["id"] == "observed_defect"
    a = st["fix"]["attempts"][-1]
    assert a["repro_failed_on_base"] and a["repro_passed_with_fix"] and a["suite_green"]
    assert a["edits"][0]["path"] == "collections_app/reports.py"
    assert ("patch", "collections_app/reports.py", True) in platform.llm.calls     # fixer told which test must pass
    assert c["stage"] == "follow_up" and st["pr"]["pr"].startswith("PR-")
    assert "mask: bool = True" in st["pr"]["diff"] and "test_repro_observed_defect.py" in st["pr"]["diff"]


def test_failing_test_for_a_different_symptom_is_rejected(platform):
    """Seen live on Azure: 'dialer hangs up after 10 s' -> test demanding calls at 19:00 -> a PR that
    would break the compliance window. The review rejects it and the case escalates without a PR."""
    platform.llm = ScriptedLLM(WRONG_SYMPTOM_REPRO, [])          # every review says "not the reported problem"
    c = run_case(platform, "rahul", "The dialer hangs up calls after 10 seconds, it never did this before.",
                 "It used to work fine. Calls should stay connected.")
    st = c["state"]
    assert not st.get("reproduced") and not st.get("pr") and c["stage"] == "escalated"
    assert len(st["repro_attempts"]) == 3 and all("rejected" in a for a in st["repro_attempts"])
    assert sum(1 for x in platform.llm.calls if x[0] == "diagnose" and x[2] and "REJECTED" in x[2]) == 2


def test_test_that_violates_a_business_rule_is_rejected_even_if_relevant(platform):
    violates = {"shows_reported_problem": True, "rule_verdicts": [{"rule_id": "R-EXPORT-01", "test_expectation": "violates_rule"}],
                "reason": "asks for unmasked phones"}
    platform.llm = ScriptedLLM(GOOD_REPRO, [violates] * 6)
    st = run_case(platform)["state"]
    assert not st.get("pr") and "conflicts with R-EXPORT-01" in st["repro_attempts"][0]


def test_one_dissenting_review_blocks_the_reproduction(platform):
    platform.llm = ScriptedLLM(GOOD_REPRO, [ACCEPT, {"shows_reported_problem": False, "rule_verdicts": [], "reason": "x"}] * 3)
    assert not run_case(platform)["state"].get("reproduced")


def test_test_passing_on_current_code_is_not_a_reproduction(platform):
    passing = GOOD_REPRO.replace('== "98******10"', '== "9876543210"')
    platform.llm = ScriptedLLM(passing, [ACCEPT] * 6)
    st = run_case(platform)["state"]
    assert not st.get("reproduced") and "PASSES on the current code" in st["repro_attempts"][0]
    assert not any(x[0] == "check" for x in platform.llm.calls)            # never reaches review


# ---- where permitted: rule-governed code needs the rule owner's sign-off --------------------
def test_rule_governed_pr_needs_compliance_signoff_before_merge(platform):
    platform.llm = ScriptedLLM(GOOD_REPRO, [ACCEPT, ACCEPT])
    c = run_case(platform)
    assert c["state"]["pr_signoff"] == ["R-EXPORT-01"]
    with pytest.raises(Exception, match="Compliance must sign off"):
        platform.merge_pr(c["id"], "dev")
    with pytest.raises(Exception, match="only compliance"):
        platform.signoff_pr(c["id"], "dev")
    platform.signoff_pr(c["id"], "kavya")
    platform.merge_pr(c["id"], "dev")
    assert "mask: bool = True" in (platform.settings.deployed / "collections_app/reports.py").read_text(encoding="utf-8")


# ---- test and merge integrity ----------------------------------------------------------------
def test_patch_path_escape_is_denied(platform):
    cid = platform.create_case("priya", "x")
    case = platform.store.get_case(cid)
    for bad in ["collections_app/../tests/test_dashboard.py", "../outside.py", "/etc/x.py", "C:/x.py", "collections_app/./../x.py"]:
        r = platform.gw.call(case, "fixer", "workspace_write", {"case_id": cid, "edits": [{"path": bad, "create": "x"}]})
        assert not r["ok"] and "not a plain path" in r["error"], bad


def test_green_requires_tests_to_have_run(platform):
    cid = "CASE-green"
    ws = workspace_prepare(platform.settings, cid)
    (ws / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n", encoding="utf-8")
    r = run_tests(platform.settings, cid)
    assert r["returncode"] == 0 and not r["green"]


def test_stale_pr_cannot_revert_a_newer_release_and_repro_tests_are_kept(platform):
    s = platform.settings
    for cid in ("CASE-a", "CASE-b"):
        workspace_prepare(s, cid)
    old = "def export_csv(rows: list[dict], mask: bool = False) -> str:"
    workspace_write(s, "CASE-a", [{"path": "collections_app/reports.py", "old": old, "new": old.replace("False", "True")},
                                  {"path": "tests/test_repro_a.py", "create": GOOD_REPRO}])
    workspace_write(s, "CASE-b", [{"path": "collections_app/reports.py", "old": old, "new": old + "  # b"}])
    from app.tools import merge_pr_to_deployed, open_pr, ToolError
    open_pr(s, "CASE-a", "a", "a"), open_pr(s, "CASE-b", "b", "b")
    assert merge_pr_to_deployed(s, "CASE-a")["regression_tests_kept"] == ["tests/test_repro_a.py"]
    with pytest.raises(ToolError, match="rebased"):
        merge_pr_to_deployed(s, "CASE-b")                    # would have reverted CASE-a's fix
    assert "mask: bool = True" in (s.deployed / "collections_app/reports.py").read_text(encoding="utf-8")
    assert (workspace_prepare(s, "CASE-c") / "tests/test_repro_a.py").exists()   # future fixes must keep it green


def test_running_out_of_candidates_escalates_instead_of_sticking(platform):
    platform.llm = ScriptedLLM(GOOD_REPRO, [ACCEPT, ACCEPT], patch={"hypothesis": "h", "old": "nope", "new": "x", "repro_test": "x"})
    c = run_case(platform)
    assert c["state"]["fix"]["attempts"][-1]["outcome"] == "exhausted" and c["stage"] == "escalated"
