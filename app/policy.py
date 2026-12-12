"""Workflow policy loader + named guard predicates.

The graph (stages, legal transitions, guards, budgets, approvals) is data in
policy/workflow.yaml. Guards are implemented once here; each has a unit test.
`load_policy` validates the file and raises PolicyError on any problem, so a
bad edit stops the service at startup instead of misbehaving at runtime.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from .config import POLICY_DIR

LOOP_AGENTS = {"intake", "investigator", "fixer", "pm"}


class PolicyError(Exception):
    pass


# ---------------------------------------------------------------- guards ----
def _last_fix(s):
    att = s.get("fix", {}).get("attempts", [])
    return att[-1] if att else {}


def _cause(s):
    return s.get("confirmed_cause") or {}


GUARDS = {
    "always": lambda c, p, st: True,
    "gathering_complete": lambda c, p, st: bool(c["state"].get("gathering_done")),
    "is_duplicate": lambda c, p, st: c["relation"] == "duplicate",
    "needs_investigation": lambda c, p, st: c["relation"] != "duplicate"
        and c["top_type"] in ("bug", "config") and not c["state"].get("flags", {}).get("reclassify"),
    "is_product_request": lambda c, p, st: c["relation"] != "duplicate"
        and c["top_type"] in ("feature", "enhancement") and bool(c["state"].get("committed")),
    "classification_uncertain": lambda c, p, st: c["top_type"] not in ("bug", "config")
        and not c["state"].get("committed"),
    "has_confirmed_bug_cause": lambda c, p, st: _cause(c["state"]).get("resolution") == "fix",
    "has_confirmed_config_cause": lambda c, p, st: _cause(c["state"]).get("resolution") == "config_change",
    "intended_behaviour_confirmed": lambda c, p, st: _cause(c["state"]).get("resolution") == "explain",
    "reclassify_needed": lambda c, p, st: bool(c["state"].get("flags", {}).get("reclassify")),
    "investigation_budget_exhausted": lambda c, p, st: not _cause(c["state"])
        and c["state"]["budgets"].get("tool_calls", 0) >= p.budget("investigate", "tool_calls"),
    "has_failing_repro_test": lambda c, p, st: (not st.test_first_guard)
        or (_last_fix(c["state"]).get("repro_failed_on_base") is True
            and _last_fix(c["state"]).get("repro_passed_with_fix") is True),
    "suite_green": lambda c, p, st: _last_fix(c["state"]).get("suite_green") is True,
    "failure_contradicts_cause": lambda c, p, st: _last_fix(c["state"]).get("outcome") == "contradicts"
        and len(c["state"]["fix"]["attempts"]) < p.budget("fix", "attempts"),
    # Running out of candidates before the budget also ends fixing (it used to leave the case in "fix").
    "fix_budget_exhausted": lambda c, p, st: (len(c["state"].get("fix", {}).get("attempts", []))
        >= p.budget("fix", "attempts") or _last_fix(c["state"]).get("outcome") == "exhausted")
        and _last_fix(c["state"]).get("suite_green") is not True,
    "verified": lambda c, p, st: c["state"].get("flags", {}).get("verification") == "passed",
    "verification_failed": lambda c, p, st: c["state"].get("flags", {}).get("verification") == "failed",
    "human_extended_budget": lambda c, p, st: bool(c["state"].get("flags", {}).get("human_extended")),
}


class Policy:
    def __init__(self, data: dict):
        self.data = data
        self.stages: dict = data["stages"]
        self.transitions: list = data["transitions"]
        self.start: str = data.get("start", "intake")
        self.severity = data.get("severity", {})
        self.classification = data.get("classification", {})

    def budget(self, stage: str, key: str) -> int:
        return int(self.stages.get(stage, {}).get("budget", {}).get(key, 10 ** 6))

    def outgoing(self, stage: str) -> list[dict]:
        return [t for t in self.transitions if t["from"] == stage]

    @staticmethod
    def guards_of(t: dict) -> list[str]:
        g = t.get("guard")
        if g is None:
            return []
        return g if isinstance(g, list) else [g]

    def guard_ok(self, t: dict, case: dict, settings) -> bool:
        return all(GUARDS[g](case, self, settings) for g in self.guards_of(t))


def validate(data: dict) -> list[str]:
    errs = []
    stages = data.get("stages") or {}
    trans = data.get("transitions") or []
    start = data.get("start", "intake")
    if start not in stages:
        errs.append(f"start stage '{start}' is not declared")
    for t in trans:
        for end in ("from", "to"):
            if t.get(end) not in stages:
                errs.append(f"transition {t} references unknown stage '{t.get(end)}'")
        g = t.get("guard")
        for name in (g if isinstance(g, list) else [g] if g else []):
            if name not in GUARDS:
                errs.append(f"unknown guard '{name}' in transition {t['from']}->{t['to']}")
        if not g and not t.get("approval"):
            errs.append(f"transition {t['from']}->{t['to']} has neither guard nor approval")
        if t.get("approval") and int(t["approval"].get("count", 1)) < 1:
            errs.append(f"approval count must be >= 1 on {t['from']}->{t['to']}")
    for name, st in stages.items():
        if st.get("agent") in LOOP_AGENTS and not st.get("single_shot") and not st.get("budget"):
            errs.append(f"stage '{name}' runs a looping agent but declares no budget")
    # reachability
    seen, frontier = {start}, [start]
    while frontier:
        s = frontier.pop()
        for t in trans:
            if t["from"] == s and t["to"] not in seen:
                seen.add(t["to"])
                frontier.append(t["to"])
    for name in stages:
        if name not in seen:
            errs.append(f"stage '{name}' is unreachable from '{start}'")
    return errs


def load_policy(path: Path | None = None) -> Policy:
    path = Path(path or POLICY_DIR / "workflow.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    errs = validate(data)
    if errs:
        raise PolicyError("Invalid workflow policy:\n  - " + "\n  - ".join(errs))
    return Policy(data)


def load_rbac(path: Path | None = None) -> dict:
    path = Path(path or POLICY_DIR / "rbac.yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))
