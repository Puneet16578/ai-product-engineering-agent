"""The workflow policy is validated at startup; each guard is unit-tested."""
import copy

import pytest
import yaml

from app.config import POLICY_DIR
from app.policy import GUARDS, Policy, PolicyError, load_policy, validate

BASE = yaml.safe_load((POLICY_DIR / "workflow.yaml").read_text(encoding="utf-8"))


def test_shipped_policy_is_valid():
    assert validate(BASE) == []
    load_policy()


def test_unknown_guard_rejected():
    d = copy.deepcopy(BASE)
    d["transitions"].append({"from": "fix", "to": "open_pr", "guard": "looks_fine_to_me"})
    with pytest.raises(PolicyError, match="unknown guard"):
        Policy(d) if not validate(d) else (_ for _ in ()).throw(PolicyError("\n".join(validate(d))))


def test_unreachable_stage_rejected():
    d = copy.deepcopy(BASE)
    d["stages"]["orphan"] = {"agent": "supervisor"}
    assert any("unreachable" in e for e in validate(d))


def test_looping_stage_without_budget_rejected():
    d = copy.deepcopy(BASE)
    del d["stages"]["fix"]["budget"]
    assert any("no budget" in e for e in validate(d))


def test_live_change_add_security_review_stage_is_a_config_edit():
    """Live-round rehearsal: insert security_review between fix and open_pr."""
    d = copy.deepcopy(BASE)
    d["stages"]["security_review"] = {"agent": "supervisor"}
    d["transitions"] = [t for t in d["transitions"] if not (t["from"] == "fix" and t["to"] == "open_pr")]
    d["transitions"] += [{"from": "fix", "to": "security_review", "guard": ["has_failing_repro_test", "suite_green"]},
                         {"from": "security_review", "to": "open_pr", "approval": {"role": "product_owner", "count": 2}}]
    assert validate(d) == []


def _case(**state):
    s = {"flags": {}, "budgets": {}, "fix": {"attempts": []}, "committed": False, "confirmed_cause": None}
    s.update(state)
    return {"relation": "new", "top_type": "bug", "state": s}


class S:
    test_first_guard = True


def test_guard_has_failing_repro_test_requires_both_runs():
    p = load_policy()
    c = _case(fix={"attempts": [{"repro_failed_on_base": True, "repro_passed_with_fix": False}]})
    assert GUARDS["has_failing_repro_test"](c, p, S) is False
    c["state"]["fix"]["attempts"][-1]["repro_passed_with_fix"] = True
    assert GUARDS["has_failing_repro_test"](c, p, S) is True


def test_guard_fix_budget_exhausted():
    p = load_policy()
    c = _case(fix={"attempts": [{"suite_green": False}] * 3})
    assert GUARDS["fix_budget_exhausted"](c, p, S)
    assert not GUARDS["failure_contradicts_cause"](c, p, S)


def test_guard_needs_investigation_blocked_while_reclassifying():
    p = load_policy()
    c = _case(flags={"reclassify": True})
    assert not GUARDS["needs_investigation"](c, p, S)
    assert GUARDS["reclassify_needed"](c, p, S)


def test_guard_resolution_routes():
    p = load_policy()
    for res, g in [("fix", "has_confirmed_bug_cause"), ("config_change", "has_confirmed_config_cause"),
                   ("explain", "intended_behaviour_confirmed")]:
        c = _case(confirmed_cause={"resolution": res})
        assert GUARDS[g](c, p, S)
