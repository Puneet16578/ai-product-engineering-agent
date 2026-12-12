"""The gateway, not the prompt, enforces permissions."""


def _case(platform):
    cid = platform.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    return platform.store.get_case(cid)


def test_r5_production_change_always_denied(platform):
    case = _case(platform)
    platform.rbac["agents"]["investigator"].append("deploy_production")
    r = platform.gw.call(case, "investigator", "deploy_production", {})
    assert r["denied"] and "R5" in r["error"]


def test_investigator_has_no_write_tools(platform):
    case = _case(platform)
    r = platform.gw.call(case, "investigator", "workspace_write", {"case_id": case["id"], "edits": []})
    assert r["denied"]


def test_fixer_cannot_edit_existing_tests(platform):
    case = _case(platform)
    r = platform.gw.call(case, "fixer", "workspace_write", {"case_id": case["id"], "edits": [
        {"path": "tests/test_dashboard.py", "old": "== 5000", "new": "== 0"}]})
    assert r["denied"] and "protected" in r["error"]


def test_fixer_cannot_add_skip_markers(platform):
    case = _case(platform)
    r = platform.gw.call(case, "fixer", "workspace_write", {"case_id": case["id"], "edits": [
        {"path": "collections_app/dashboard.py", "old": "def daily_total", "new": "@pytest.mark.skip\ndef daily_total"}]})
    assert r["denied"]


def test_r4_requires_approval(platform):
    case = _case(platform)
    platform.rbac["agents"]["investigator"].append("apply_config_staging")
    r = platform.gw.call(case, "investigator", "apply_config_staging", {"key": "k", "value": "v"})
    assert r["denied"] and "R4" in r["error"]


def test_sql_guard_blocks_writes(platform):
    case = _case(platform)
    r = platform.gw.call(case, "investigator", "query_db", {"sql": "DELETE FROM payments"})
    assert not r["ok"]


def test_phone_numbers_masked_for_requester(platform):
    case = _case(platform)
    r = platform.gw.call(case, "investigator", "query_db", {"sql": "SELECT customer_phone FROM payments LIMIT 1"})
    assert "******" in r["data"]["rows"][0]["customer_phone"]


def test_denials_are_logged(platform):
    case = _case(platform)
    platform.gw.call(case, "intake", "run_tests", {"case_id": case["id"]})
    n = platform.store.one("SELECT COUNT(*) n FROM tool_calls WHERE outcome='denied'")["n"]
    assert n >= 1


def test_injected_tool_failure_marks_evidence_unavailable(platform):
    platform.inject_failure("search_logs", "error")
    cid = platform.create_case("rahul", "The system is not allowing agents to call customers after 7 PM. Please fix this.")
    case = platform.store.get_case(cid)
    assert any("evidence unavailable: search_logs" in a for a in case["state"]["assumptions"])
    assert platform.store.one("SELECT COUNT(*) n FROM tool_calls WHERE outcome='error'")["n"] >= 1


def test_event_log_is_append_only(platform):
    import sqlite3
    import pytest
    _case(platform)
    with pytest.raises(sqlite3.DatabaseError):
        platform.store.exec("DELETE FROM events")
    with pytest.raises(sqlite3.DatabaseError):
        platform.store.exec("UPDATE events SET kind='x'")
