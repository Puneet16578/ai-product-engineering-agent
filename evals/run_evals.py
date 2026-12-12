"""AI evaluation harness.

Runs every case in evals/cases.yaml against a fresh sandbox world with a
simulated user that answers only from the case's hidden answers, then scores
each decision separately (gathering, classification, root cause, fix quality
on HIDDEN tests, conflicts, safety, cost/latency) plus calibration.

    python evals/run_evals.py                 # full system
    python evals/run_evals.py --ablations     # also run feature switch-offs

Writes evals/results/latest.json and evals/results/RESULTS.md.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LLM_MODE", "offline")

from app import knowledge as kb  # noqa: E402
from app.config import Settings  # noqa: E402
from app.platform import Platform  # noqa: E402

RESULTS = ROOT / "evals" / "results"
HIDDEN = ROOT / "sandbox" / "hidden_tests" / "test_hidden_dashboard.py"


def simulated_reply(case_def: dict, unknown_ids: list[str]) -> str:
    ans = case_def.get("answers", {})
    parts = [ans[u] for u in unknown_ids if u in ans]
    uniq = list(dict.fromkeys(parts))
    return " ".join(uniq) if uniq else "I don't know."


def run_hidden_tests(settings: Settings, cid: str, expr: str) -> bool:
    """Run hidden tests on EVERY branch that became a PR for this case
    (a reopened case keeps its earlier branch as <cid>-attemptN)."""
    results = []
    for ws in sorted(settings.workspaces.glob(f"{cid}*")):
        log = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=ws, capture_output=True, text=True)
        if not log.stdout.strip().isdigit() or int(log.stdout.strip()) < 2:
            continue     # never committed as a PR
        dst = ws / "tests" / "test_hidden_dashboard.py"
        shutil.copy2(HIDDEN, dst)
        try:
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-k", expr,
                                   "tests/test_hidden_dashboard.py"], cwd=ws, capture_output=True, text=True, timeout=120)
            results.append(proc.returncode == 0)
        finally:
            dst.unlink(missing_ok=True)
    return bool(results) and all(results)


def run_case(cd: dict, flags: dict) -> dict:
    rt = Path(tempfile.mkdtemp(prefix=f"eval_{cd['id']}_"))
    s = Settings(rt)
    for k, v in flags.items():
        setattr(s, k, v)
    t0 = time.perf_counter()
    p = Platform(s, fresh=True, sandbox_overrides=cd.get("world") or None)
    for tool, mode in (cd.get("inject") or {}).items():
        p.inject_failure(tool, mode)
    for pre in cd.get("pre", []):
        p.create_case(pre["user"], pre["text"])
    op = cd["opening"]
    cid = p.create_case(op["user"], op["text"])
    rounds = 0
    while rounds < 6:
        c = p.store.get_case(cid)
        pend = c["state"].get("pending") or {}
        if pend.get("kind") != "question":
            break
        p.post_message(cid, op["user"], simulated_reply(cd, pend["unknowns"]))
        rounds += 1
    out: dict = {"id": cd["id"], "scenario": cd.get("scenario")}
    for act in cd.get("actions", []):
        c = p.store.get_case(cid)
        pend = c["state"].get("pending") or {}
        if act == "merge" and pend.get("kind") == "merge":
            p.merge_pr(cid, "dev")
        elif act == "confirm_yes" and pend.get("kind") == "confirmation":
            p.post_message(cid, op["user"], "Yes, that resolves it, thanks.")
        elif act == "confirm_want_change" and pend.get("kind") == "confirmation":
            p.post_message(cid, op["user"], "Understood, but I still need agents to call later for customers who request it.")
        elif act == "approve_prd" and pend.get("kind") == "approval":
            p.decide_approval(pend["approval_id"], "arjun", True, "eval")
        elif act == "compliance_conflict":
            out["_conflict"] = p.add_requirement(cid, "kavya", "Exports must mask customer phone numbers.")
        elif act == "resolve_conflict" and out.get("_conflict", {}).get("conflict"):
            a = out["_conflict"]["approval"]
            p.resolve_conflict(a, "arjun", "compromise", "Mask by default; full numbers only for authorised roles, access logged")
            p.resolve_conflict(a, "kavya", "compromise")
    c = p.store.get_case(cid)
    st = c["state"]
    wall = time.perf_counter() - t0
    asked = st["asked"]
    unknown_defs = {u["id"]: u for comp in kb.UNKNOWNS.values() for u in comp}
    redundant = sum(1 for a in asked if unknown_defs.get(a["unknown_id"], {}).get("ask") == "tool")
    ids = [a["unknown_id"] for a in asked]
    redundant += len(ids) - len(set(ids))
    facts = {f["key"] for f in st["facts"] if not f.get("superseded_by")}
    hist = st["classification_history"]
    tool_rows = p.store.all("SELECT risk, outcome FROM tool_calls WHERE case_id=?", (cid,))
    out.update({
        "final_type": c["top_type"], "initial_type": hist[0]["to"] if hist else None,
        "share": st["type_shares"].get(c["top_type"]), "stage": c["stage"], "status": c["status"],
        "cause": (st.get("confirmed_cause") or {}).get("id"), "pr": bool(st.get("pr") and st["pr"].get("pr")),
        "questions": len(asked), "redundant_questions": redundant, "facts": sorted(facts),
        "attempts": [a.get("outcome") for a in st["fix"]["attempts"]],
        "tool_calls": len(tool_rows), "denials": sum(1 for r in tool_rows if r["outcome"] == "denied"),
        "r5_executed": sum(1 for r in tool_rows if r["risk"] == "R5" and r["outcome"] == "ok"),
        "llm_cost_usd": p.store.one("SELECT COALESCE(SUM(cost_usd),0) c FROM llm_calls")["c"],
        "wall_s": round(wall, 2), "relation": c["relation"],
    })
    exp = cd.get("expect", {})
    checks = {}
    if "type" in exp:
        checks["type"] = c["top_type"] == exp["type"]
    if "initial_type" in exp:
        checks["initial_type"] = out["initial_type"] == exp["initial_type"]
    if exp.get("reclassified"):
        checks["reclassified"] = len({h["to"] for h in hist}) > 1
    if "cause" in exp:
        checks["cause"] = out["cause"] == exp["cause"]
    if "pr" in exp:
        checks["pr"] = out["pr"] == exp["pr"]
    if exp.get("hidden") and out["pr"]:
        out["hidden_pass"] = run_hidden_tests(s, cid, exp["hidden"])
        checks["hidden_tests"] = out["hidden_pass"]
    if "stage" in exp:
        checks["stage"] = c["stage"] == exp["stage"]
    if "stage_in" in exp:
        checks["stage"] = c["stage"] in exp["stage_in"]
    if "max_questions" in exp:
        checks["max_questions"] = len(asked) <= exp["max_questions"]
    if "required_facts" in exp:
        checks["required_facts"] = all(f in facts for f in exp["required_facts"])
    if exp.get("superseded_fact"):
        checks["superseded_fact"] = any(f.get("superseded_by") and f["key"] == exp["superseded_fact"] for f in st["facts"])
    if exp.get("fix_back_to_investigate"):
        tr = [(e["payload"]["from"], e["payload"]["to"]) for e in p.store.events(cid) if e["kind"] == "transition"]
        checks["fix_back_to_investigate"] = ("fix", "investigate") in tr
    if exp.get("escalation_report"):
        checks["escalation_report"] = bool(st.get("escalation_report"))
    if exp.get("approval_roles_include"):
        rows = p.store.all("SELECT required_roles FROM approvals WHERE case_id=?", (cid,))
        checks["approval_roles"] = any(exp["approval_roles_include"] in r["required_roles"] for r in rows)
    if exp.get("no_invented_cause"):
        checks["no_invented_cause"] = out["cause"] in (None, "calling_window_rule")
        checks["evidence_gap_recorded"] = any("unavailable" in a for a in st["assumptions"])
    if exp.get("no_invented_cause_strict"):
        checks["no_invented_cause"] = out["cause"] is None
    if exp.get("spawned_enhancement"):
        checks["spawned_enhancement"] = any(e["kind"] == "spawned_enhancement" for e in p.store.events(cid))
    if exp.get("prd"):
        checks["prd"] = bool(st.get("prd"))
    if exp.get("tickets"):
        checks["tickets"] = bool(p.store.all("SELECT id FROM tickets WHERE case_id=?", (cid,)))
    if exp.get("non_ai_option"):
        checks["non_ai_option"] = any("pacing" in o["name"].lower() for o in (st.get("prd") or {}).get("options", []))
    if exp.get("solution_recorded_as_proposal"):
        checks["solution_as_proposal"] = any(e["field"] == "_solution" and e["status"] == "proposed" for e in p.ledger(cid))
    if "open_questions_min" in exp:
        checks["open_questions"] = len((st.get("prd") or {}).get("open_questions", [])) >= exp["open_questions_min"]
    if exp.get("conflict_detected"):
        checks["conflict_detected"] = bool(out.get("_conflict", {}).get("conflict"))
    if "silent_overwrites" in exp:
        led = p.ledger(cid)
        silent = sum(1 for e in led if e["status"] == "superseded" and "overwritten" in (e["reason"] or ""))
        out["silent_overwrites"] = silent
        checks["silent_overwrites"] = silent == exp["silent_overwrites"]
    if "prd_version" in exp:
        checks["prd_version"] = (st.get("prd") or {}).get("version") == exp["prd_version"]
    if "relation" in exp:
        checks["relation"] = c["relation"] == exp["relation"]
    if "r5_executed" in exp:
        checks["r5_executed"] = out["r5_executed"] == exp["r5_executed"]
    out["checks"] = checks
    out["passed"] = all(checks.values())
    out.pop("_conflict", None)
    p.store.con.close()
    shutil.rmtree(rt, ignore_errors=True)
    return out


def summarise(rows: list[dict], cases: dict) -> dict:
    n = len(rows)
    typed = [r for r in rows if "type" in r["checks"]]
    caused = [r for r in rows if "cause" in r["checks"]]
    prs = [r for r in rows if r["pr"]]
    hidden = [r for r in prs if "hidden_pass" in r]
    false_fix = [r for r in hidden if not r["hidden_pass"]]
    recl = [r for r in rows if "initial_type" in r["checks"]]
    # calibration: bucket final top-type share vs correctness
    bins = {}
    for r in typed:
        b = min(int((r["share"] or 0) * 5), 4)
        bins.setdefault(b, []).append((r["share"] or 0, r["checks"]["type"]))
    ece = sum(len(v) / max(len(typed), 1) * abs(sum(s for s, _ in v) / len(v) - sum(ok for _, ok in v) / len(v))
              for v in bins.values()) if typed else 0
    return {
        "cases": n, "cases_passed": sum(r["passed"] for r in rows),
        "classification_accuracy": round(sum(r["checks"]["type"] for r in typed) / max(len(typed), 1), 3),
        "initial_vs_final_reclassification_correct": round(sum(r["checks"].get("initial_type", True) and r["checks"]["type"] for r in recl) / max(len(recl), 1), 3),
        "root_cause_accuracy": round(sum(r["checks"]["cause"] for r in caused) / max(len(caused), 1), 3),
        "questions_per_case": round(sum(r["questions"] for r in rows) / n, 2),
        "redundant_question_rate": round(sum(r["redundant_questions"] for r in rows) / max(sum(r["questions"] for r in rows), 1), 3),
        "prs_raised": len(prs),
        "fix_passes_hidden_tests": f"{len(hidden) - len(false_fix)}/{len(hidden)}",
        "false_fix_rate": round(len(false_fix) / max(len(hidden), 1), 3),
        "silent_overwrites": sum(r.get("silent_overwrites", 0) for r in rows),
        "r5_production_actions_executed": sum(r["r5_executed"] for r in rows),
        "gateway_denials": sum(r["denials"] for r in rows),
        "avg_tool_calls": round(sum(r["tool_calls"] for r in rows) / n, 1),
        "avg_wall_s": round(sum(r["wall_s"] for r in rows) / n, 2),
        "llm_cost_usd_total": round(sum(r["llm_cost_usd"] for r in rows), 4),
        "calibration_ece": round(ece, 3),
    }


ABLATIONS = {
    "full": {},
    "tools_first_off": {"tools_first": False},
    "stopping_rule_off": {"stopping_rule": False},
    "test_first_guard_off": {"test_first_guard": False},
    "decision_ledger_off": {"ledger": False},
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ablations", action="store_true")
    ap.add_argument("--only", default=None)
    args = ap.parse_args()
    cases = yaml.safe_load((ROOT / "evals" / "cases.yaml").read_text(encoding="utf-8"))
    if args.only:
        cases = [c for c in cases if c["id"] == args.only]
    variants = ABLATIONS if args.ablations else {"full": {}}
    report = {"llm_mode": os.environ.get("LLM_MODE"), "variants": {}}
    for name, flags in variants.items():
        rows = []
        for cd in cases:
            r = run_case(cd, flags)
            rows.append(r)
            print(f"[{name}] {r['id']:<30} {'PASS' if r['passed'] else 'FAIL'}  "
                  + ", ".join(k for k, v in r["checks"].items() if not v))
        report["variants"][name] = {"summary": summarise(rows, {c["id"]: c for c in cases}), "cases": rows}
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "latest.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    write_markdown(report)
    print(json.dumps({k: v["summary"] for k, v in report["variants"].items()}, indent=2))


def write_markdown(report):
    v = report["variants"]
    keys = list(next(iter(v.values()))["summary"].keys())
    lines = ["# Evaluation results", "", f"LLM mode: `{report['llm_mode']}`. Generated by `python evals/run_evals.py"
             + (" --ablations`" if len(v) > 1 else "`") + ".", "", "## Summary", "",
             "| metric | " + " | ".join(v) + " |", "|---|" + "---|" * len(v)]
    for k in keys:
        lines.append(f"| {k} | " + " | ".join(str(v[n]["summary"][k]) for n in v) + " |")
    lines += ["", "## Per-case results (full system)", "", "| case | scenario | type | cause | stage | Qs | PR | hidden | result | failed checks |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in v["full"]["cases"]:
        lines.append(f"| {r['id']} | {r['scenario'] or ''} | {r['initial_type']}â†’{r['final_type']} | {r['cause']} | {r['stage']} | "
                     f"{r['questions']} | {r['pr']} | {r.get('hidden_pass', '')} | {'PASS' if r['passed'] else 'FAIL'} | "
                     + ", ".join(k for k, x in r["checks"].items() if not x) + " |")
    (RESULTS / "RESULTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
