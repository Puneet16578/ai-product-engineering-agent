"""Case orchestrator: a supervisor running each case over the policy-defined
state graph, plus the specialist agents (Intake, Investigator, Fixer, PM,
Follow-up) as stage handlers.

Rules of the road (see docs/ARCHITECTURE.md):
* The agent proposes; code decides. Stage handlers do work and write evidence;
  only `_advance` moves a case, and only along transitions whose guards pass.
* Checkpoint after every step: the case row is saved and an event appended,
  so a crash resumes from the last step (`resume`).
* Every tool call goes through the gateway.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import classifier as clf
from . import knowledge as kb
from .config import SANDBOX_SRC, Settings
from .db import Store, new_id, now
from .gateway import ToolGateway
from .llm import ClaudeLLM, make_llm, patch_problems
from .policy import load_policy, load_rbac
from .tools import (ToolError, merge_pr_to_deployed, reset_deployed, workspace_diff, workspace_prepare,
                    workspace_reset_file)

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


class PlatformError(Exception):
    pass


def _initial_state() -> dict:
    return {"facts": [], "tags": [], "causes": [], "asked": [], "dropped": [], "assumptions": [],
            "component": None, "type_shares": {}, "committed": False, "confirmed_cause": None,
            "budgets": {"question_rounds": 0, "tool_calls": 0}, "fix": {"attempts": []},
            "flags": {}, "pending": None, "classification_history": [], "bug_statement": None,
            "prd": None, "pr": None, "config_diff": None, "original_text": "", "investigated": False,
            "resolution_note": None}


class Platform:
    def __init__(self, settings: Settings | None = None, fresh: bool = False, sandbox_overrides: dict | None = None):
        self.settings = settings or Settings()
        s = self.settings
        if fresh and s.runtime.exists():
            shutil.rmtree(s.runtime, ignore_errors=True)
        s.ensure()
        if not s.sandbox_db.exists() or sandbox_overrides is not None:
            from sandbox.seed import build  # noqa: WPS433
            build(s.sandbox_db, s.logs, sandbox_overrides)
        if not (s.deployed / "collections_app").exists():
            reset_deployed(s)
        self.store = Store(s.platform_db)
        self.policy = load_policy()
        self.rbac = load_rbac()
        self.gw = ToolGateway(self.store, s, self.rbac)
        self._register_internal_tools()
        self.llm = make_llm(s, self.store)
        self.fixer_mode = None   # failure injection: "sabotage" makes patches no-ops
        self._seed_knowledge()

    # ================================================================ setup
    def _register_internal_tools(self):
        g = self.gw
        g.register("case_read", lambda case, **_: {"case": case["id"], "stage": case["stage"]})
        g.register("knowledge_search", lambda case, query="", **_: self._knowledge_search(query))
        g.register("similar_cases", lambda case, text="", component=None, **_: self._similar(case, text, component))
        g.register("send_message", lambda case, to_role=None, to_user=None, text="", kind="update", **_:
                   self.store.notify(case["id"] if case else None, kind, text, to_user, to_role) or {"sent": True})
        g.register("create_ticket", lambda case, title, body="", req_ids=None, **_: self._create_ticket(case, title, body, req_ids))
        g.register("apply_config_staging", lambda case, key, value, **_: {"staging": True, "key": key, "value": value})

    def _seed_knowledge(self):
        if self.store.one("SELECT id FROM knowledge LIMIT 1"):
            return
        items = [
            ("KB-bug-2025-07", "resolved_bug", "Reports total off by timezone (2025)",
             "Monthly report used UTC month boundary; fixed by converting to business timezone (IST) before grouping.",
             "reports", "past case", "eng"),
            ("KB-case-open-dialer", "open_case", "Dialer very slow for team B",
             "Open: agents in team B wait long between calls; idle time high. Suspected pacing config.",
             "dialer", "case CASE-hist01", "team_lead"),
            ("KB-doc-calling-window", "doc", "Calling window policy",
             "Recovery calls only 08:00-19:00 IST (RBI Fair Practices Code). Owned by Compliance. Changing it needs Compliance sign-off.",
             "dialer", "compliance handbook v3", "compliance"),
            ("KB-doc-reports", "doc", "Reports module", "CSV export of payments exists (fields ts, amount, agent, team, phone). "
             "Phones must be masked unless role authorised (R-EXPORT-01).", "reports", "product docs", "product"),
        ]
        for i in items:
            self.store.exec("INSERT INTO knowledge(id,kind,title,body,component,source,owner,version,verified_at) "
                            "VALUES (?,?,?,?,?,?,?,1,'2026-11-01')", i)

    def _knowledge_search(self, query: str) -> dict:
        words = {w for w in re.findall(r"[a-z]+", query.lower()) if len(w) > 3}
        rows = self.store.all("SELECT * FROM knowledge WHERE kind NOT LIKE 'learned_%'")
        scored = []
        for r in rows:
            text = (r["title"] + " " + r["body"]).lower()
            s = sum(1 for w in words if w in text)
            if s:
                scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        return {"results": [dict(r, score=s) for s, r in scored[:5]]}

    def _similar(self, case, text, component) -> dict:
        words = kb.concepts(text)
        out = []
        for r in self.store.all("SELECT id, title, state, status, stage, relation FROM cases WHERE id != ?",
                                (case["id"] if case else "",)):
            st = json.loads(r["state"])
            if component and st.get("component") != component:
                continue
            other = kb.concepts(st.get("original_text") or r["title"])
            if not words or not other:
                continue
            j = len(words & other) / len(words | other)
            if j >= 0.3:
                out.append({"id": r["id"], "title": r["title"], "status": r["status"], "stage": r["stage"],
                            "similarity": round(j, 2), "facts": self._facts_of(st),
                            "released": bool(st.get("flags", {}).get("merged")),
                            "cause": (st.get("confirmed_cause") or {}).get("id")})
        return {"cases": sorted(out, key=lambda c: -c["similarity"])}

    # ============================================================ helpers
    @staticmethod
    def _facts_of(state) -> dict:
        return {f["key"]: f["value"] for f in state["facts"] if not f.get("superseded_by")}

    def user(self, name: str) -> dict:
        u = self.rbac["users"].get(name)
        if not u:
            raise PlatformError(f"unknown user '{name}'")
        return dict(u, name=name)

    def _add_fact(self, case, key, value, source, text=None, confidence="high"):
        st = case["state"]
        cur = [f for f in st["facts"] if f["key"] == key and not f.get("superseded_by")]
        if cur and cur[0]["value"] == value:
            return
        fid = f"F{len(st['facts']) + 1}"
        for f in cur:  # corrections never delete; the old fact is kept and marked
            f["superseded_by"] = fid
            self.store.event(case["id"], source, "fact_superseded", {"old": f, "new_value": value})
        st["facts"].append({"id": fid, "key": key, "value": value, "text": text or f"{key} = {value}",
                            "source": source, "confidence": confidence, "ts": now()})

    def _add_tags(self, case, tags):
        st = case["state"]
        seen = {(t["target"], t["text"]) for t in st["tags"]}
        for t in tags:
            if (t["target"], t["text"]) not in seen:
                fid = f"E{len(st['tags']) + 1}"
                st["tags"].append(dict(t, fact_id=fid))
                seen.add((t["target"], t["text"]))

    def _say(self, case, text, meta=None):
        self.store.message(case["id"], "ai", "assistant", text, meta)

    def _wait(self, case, pending: dict, text: str | None = None):
        case["state"]["pending"] = pending
        case["status"] = "waiting"
        if text:
            self._say(case, text, {"pending": pending.get("kind")})

    def _tool(self, case, agent, tool, **args):
        res = self.gw.call(case, agent, tool, args)
        if agent == "investigator":
            case["state"]["budgets"]["tool_calls"] = case["state"]["budgets"].get("tool_calls", 0) + 1
        if not res["ok"]:
            note = f"evidence unavailable: {tool} ({res.get('error')})"
            if note not in case["state"]["assumptions"]:
                case["state"]["assumptions"].append(note)
            return None
        return res["data"]

    def _rescore(self, case, reason: str, actor="classifier"):
        st = case["state"]
        shares, causes = clf.score(st, self.policy.classification.get("weights", {}))
        prev = case["top_type"]
        st["type_shares"] = shares
        cmap = {c["id"]: c["score"] for c in causes}
        for c in st["causes"]:
            c["score"] = cmap.get(c["id"], 0)
        st["causes"].sort(key=lambda c: -c["score"])
        (top, s1), _ = clf.top_two(shares)
        st["committed"] = clf.commit_ok(shares, self.policy.classification)
        if top != prev:
            case["top_type"] = top
            entry = {"from": prev, "to": top, "shares": shares, "reason": reason, "ts": now()}
            st["classification_history"].append(entry)
            self.store.event(case["id"], actor, "classification_changed" if prev else "classified", entry)
        return shares, causes

    # =========================================================== public API
    def create_case(self, user: str, text: str) -> str:
        u = self.user(user)
        # Context across conversations: attach to the requester's matching open case.
        comp = kb.detect_component(text)
        for r in self.store.all("SELECT id, state FROM cases WHERE requester=? AND status != 'closed'", (user,)):
            st = json.loads(r["state"])
            if st.get("component") == comp and comp and self._similar({"id": "x"}, text, comp)["cases"]:
                sims = [c for c in self._similar({"id": "x"}, text, comp)["cases"] if c["id"] == r["id"]]
                if sims and sims[0]["similarity"] >= 0.5:
                    self.store.event(r["id"], user, "conversation_attached", {"text": text})
                    self.post_message(r["id"], user, text)
                    return r["id"]
        state = _initial_state()
        state["original_text"] = text
        cid = self.store.create_case(text[:90], user, u["role"], u["team"], state, self.policy.start)
        self.store.event(cid, user, "case_created", {"text": text, "role": u["role"]})
        self.store.message(cid, user, "user", text)
        case = self.store.get_case(cid)
        self._run(case)
        return cid

    def post_message(self, cid: str, user: str, text: str) -> list[dict]:
        case = self._case(cid)
        n_before = len(self.store.messages(cid))
        self.store.message(cid, user, "user", text)
        self.store.event(cid, user, "message", {"text": text})
        st = case["state"]
        facts = self.llm.extract_facts(text, self.settings.today, case_id=cid)
        pending = st.get("pending") or {}
        if pending.get("kind") == "confirmation":
            # Record what the reply says ("It's for 11 Dec") before reading it as yes/no, so a reopened
            # investigation works from the corrected facts.
            for k, v in facts.items():
                if not k.startswith("_"):
                    self._add_fact(case, k, v, f"user:{user}", text=f"{user}: {text}")
            return self._confirmation_reply(case, user, text, n_before)
        if pending.get("kind") == "question" and facts.get("_clarify"):
            # The user asked us something ("what do you mean?"): explain, keep the question open.
            self._explain_pending(case, pending)
            self.store.save_case(case)
            return self.store.messages(cid)[n_before:]
        before = self._facts_of(st)
        for k, v in facts.items():
            if not k.startswith("_"):
                self._add_fact(case, k, v, f"user:{user}", text=f"{user}: {text}")
        if pending.get("kind") == "question" and "nature" in pending.get("unknowns", []) and facts.get("nature"):
            self._nature_tag(case, facts["nature"], "strong", text)
        if pending.get("kind") == "question":
            for uid in pending.get("unknowns", []):
                rec = self._asked_rec(st, uid)
                u = self._unknown(st, uid)
                if rec is None:
                    continue
                rec["answer"] = text
                rec.setdefault("replies", []).append(text)
                if not u or u["fact"] in self._facts_of(st):
                    rec["resolved"] = True
                elif facts.get("_unknown"):
                    rec["resolved"] = True
                    st["assumptions"].append(f"User does not know: {u['question'] if u else rec['question']}")
                elif u.get("free_text"):
                    weak = kb.weak_pm_answer(uid, text)
                    if not weak:
                        self._add_fact(case, u["fact"], text, f"user:{user}", confidence="medium")
                        rec["resolved"] = True
                    else:
                        rec["resolved"], rec["weak_reason"] = False, weak
                        self.store.event(cid, "pm", "answer_challenged", {"unknown": uid, "reply": text, "why": weak})
                    # A reply to another question that describes the pain is the business problem.
                    if (uid != "pm_problem" and kb.PAIN.search(text) and len(text.split()) >= 6
                            and not self._facts_of(st).get("business_problem")
                            and any(a["unknown_id"] == "pm_problem" for a in st["asked"])):
                        self._add_fact(case, "business_problem", text, f"user:{user}", confidence="medium")
                        prec = self._asked_rec(st, "pm_problem")
                        if prec is not None:
                            prec["resolved"] = True
                else:
                    # The reply did not contain this piece (partial or vague answer): keep it open so
                    # intake can follow up once, instead of treating the question as answered.
                    rec["resolved"] = False
                    self.store.event(cid, "intake", "answer_incomplete", {"unknown": uid, "reply": text})
            st["pending"] = None
            case["status"] = "open"
            self._close_commitments(case, "answers from requester")
        elif case["status"] == "closed":
            if re.search(r"\b(still|again|not fixed|wrong)\b", text.lower()):
                st["flags"]["verification"] = "failed"
                case["status"] = "open"
                self.store.event(cid, user, "reopen_requested", {"text": text})
        elif case["stage"] == "follow_up" or case["status"] != "waiting":
            case["status"] = "open"
        if pending.get("kind") != "question" and case["stage"] != "intake" and st.get("intake_init"):
            self._acknowledge_changes(case, before, facts)
        self._rescore(case, f"new information from {user}")
        self.store.save_case(case)
        self._run(case)
        return self.store.messages(cid)[n_before:]

    def _confirmation_reply(self, case, user, text, n_before):
        st = case["state"]
        if user != case["requester"] and self.user(user)["role"] != "admin":
            raise PlatformError("only the requester can confirm resolution")
        t = text.lower()
        positive = re.search(r"\b(yes|confirmed|works|resolved|matches|ok|thanks|fine)\b", t) and not re.search(r"\b(not|no|still)\b", t)
        st["pending"] = None
        case["status"] = "open"
        if st["confirmed_cause"] and st["confirmed_cause"].get("resolution") == "explain" and re.search(r"\b(need|want|change|later)\b", t) and not positive:
            child = self._spawn_enhancement(case, user, text)
            st["resolution_note"] = f"Explained; requester still wants a change -> enhancement case {child}"
            st["flags"]["verification"] = "passed"
        elif positive:
            st["flags"]["verification"] = "passed"
        else:
            st["flags"]["verification"] = "failed"
            self.store.exec("INSERT INTO feedback VALUES (?,?,?,?,?,?,?,?)",
                            (new_id("FB"), case["id"], "resolution", "resolved", "not resolved", text,
                             json.dumps({"cause": st.get("confirmed_cause")}), now()))
        self.store.event(case["id"], user, "requester_confirmation", {"text": text, "positive": bool(positive)})
        self.store.save_case(case)
        self._run(case)
        return self.store.messages(case["id"])[n_before:]

    def _spawn_enhancement(self, case, user, text) -> str:
        cid = self.create_case(user, f"Enhancement request: allow calling later than current window. {text}")
        child = self._case(cid)
        child["parent_id"] = case["id"]
        child["relation"] = "related"
        self.store.save_case(child)
        self.store.event(case["id"], "supervisor", "spawned_enhancement", {"child": cid})
        return cid

    def resume(self, cid: str):
        """Recovery after a crash: continue from the last checkpoint."""
        case = self._case(cid)
        self.store.event(cid, "system", "resumed", {"stage": case["stage"]})
        if case["status"] == "open":
            self._run(case)
        return self._case(cid)

    def _case(self, cid):
        case = self.store.get_case(cid)
        if not case:
            raise PlatformError(f"no case {cid}")
        return case

    # ============================================================ the loop
    def _run(self, case, max_steps: int = 40):
        seen: dict = {}
        for _ in range(max_steps):
            key = case["stage"]
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 4:   # agent going in circles -> stop, summarise, escalate
                self.store.event(case["id"], "supervisor", "loop_detected", {"stage": key})
                self._wait(case, {"kind": "triage"}, f"I'm going in circles at '{key}', so I've stopped and flagged this for a human.")
                break
            if case["status"] in ("waiting", "closed"):
                break
            stage = case["stage"]
            handler = getattr(self, f"_stage_{stage}", None)
            if handler:
                handler(case)
            self.store.save_case(case)   # checkpoint
            if case["status"] in ("waiting", "closed"):
                break
            if not self._advance(case):
                break
        self.store.save_case(case)

    def _advance(self, case) -> bool:
        stage = case["stage"]
        for t in self.policy.outgoing(stage):
            if t.get("approval"):
                ok = self._approval_gate(case, t)
                if ok is None:
                    return False      # waiting for humans
                if not ok:
                    continue
            elif not self.policy.guard_ok(t, case, self.settings):
                continue
            case["stage"] = t["to"]
            self.store.event(case["id"], "supervisor", "transition",
                             {"from": stage, "to": t["to"], "guard": t.get("guard"), "approval": t.get("approval")})
            if self.policy.stages[t["to"]].get("terminal"):
                case["status"] = "closed"
                self._on_closed(case)
            return True
        return False

    # ------------------------------------------------------- approvals ----
    def _approval_gate(self, case, t) -> bool | None:
        kind = f"{t['from']}->{t['to']}"
        row = self.store.one("SELECT * FROM approvals WHERE case_id=? AND kind=? ORDER BY ts DESC LIMIT 1",
                             (case["id"], kind))
        version = (case["state"].get("prd") or {}).get("version", 1)
        if row and row["status"] == "approved" and row["version"] == version:
            return True
        if row and row["status"] == "pending":
            self._wait(case, {"kind": "approval", "approval_id": row["id"]})
            return None
        if row and row["status"] == "rejected" and row["version"] == version:
            self._wait(case, {"kind": "rejected", "approval_id": row["id"]},
                       f"The {kind} approval was rejected by {row['decided_by']}: {row['reason']}. "
                       "Tell me what should change and I will revise it.")
            return None
        role_sets = self._required_roles(case, t)
        aid = new_id("APR")
        payload = self._approval_payload(case, t)
        self.store.exec("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, case["id"], kind, json.dumps(role_sets), json.dumps(payload, default=str),
                         "pending", None, None, version, now(), None))
        self.store.event(case["id"], "supervisor", "approval_requested", {"approval": aid, "roles": role_sets, "kind": kind})
        for rs in role_sets:
            self.store.notify(case["id"], "approval_request", f"Approval needed ({kind}): {payload.get('summary')}", to_role=rs[0])
        self._add_commitment(case, "approval", f"approval {aid}", role_sets[0][0], 24)
        self._wait(case, {"kind": "approval", "approval_id": aid},
                   f"Waiting for approval from {' + '.join('/'.join(r) for r in role_sets)}: {payload.get('summary')}")
        return None

    def _required_roles(self, case, t) -> list[list[str]]:
        role = t["approval"]["role"]
        count = int(t["approval"].get("count", 1))
        base = self.rbac["approval_roles"].get(role, [role])
        sets = [list(base) for _ in range(count)]
        diff = case["state"].get("config_diff") or {}
        if role == "config_owner" and diff:
            owner = diff.get("owner_role")
            sets[0] = [owner, "admin"] if owner else sets[0]
            if diff.get("regulatory") and owner != "compliance":
                sets.append(["compliance", "admin"])
        return sets

    def _approval_payload(self, case, t) -> dict:
        st = case["state"]
        if t["to"] == "follow_up" and st.get("config_diff"):
            d = st["config_diff"]
            return {"summary": f"{d['action']}", "diff": d}
        if st.get("prd"):
            return {"summary": f"PRD v{st['prd']['version']}: {st['prd']['title']}", "prd_version": st["prd"]["version"]}
        return {"summary": t["to"]}

    def decide_approval(self, approval_id: str, user: str, approve: bool, reason: str = "") -> dict:
        u = self.user(user)
        row = self.store.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not row or row["status"] != "pending":
            raise PlatformError("approval not found or not pending")
        sets = json.loads(row["required_roles"])
        payload = json.loads(row["payload"])
        signed = payload.setdefault("signed", [])
        open_sets = [i for i, rs in enumerate(sets) if i not in [s["set"] for s in signed]]
        match = next((i for i in open_sets if u["role"] in sets[i]), None)
        if match is None:
            self.store.event(row["case_id"], user, "approval_denied_rbac", {"approval": approval_id, "role": u["role"]})
            raise PlatformError(f"role '{u['role']}' cannot decide this approval (needs {sets})")
        case = self._case(row["case_id"])
        if not approve:
            self.store.exec("UPDATE approvals SET status='rejected', decided_by=?, reason=?, decided_at=? WHERE id=?",
                            (user, reason, now(), approval_id))
            self.store.event(case["id"], user, "approval_rejected", {"approval": approval_id, "reason": reason})
            self.store.exec("INSERT INTO feedback VALUES (?,?,?,?,?,?,?,?)",
                            (new_id("FB"), case["id"], row["kind"], "approve", "reject", reason, json.dumps(payload), now()))
        else:
            signed.append({"set": match, "user": user, "role": u["role"], "ts": now()})
            done = len(signed) == len(sets)
            self.store.exec("UPDATE approvals SET payload=?, status=?, decided_by=?, reason=?, decided_at=? WHERE id=?",
                            (json.dumps(payload), "approved" if done else "pending", user, reason, now(), approval_id))
            self.store.event(case["id"], user, "approval_signed", {"approval": approval_id, "complete": done})
            if not done:
                return {"status": "pending", "remaining": [sets[i] for i in range(len(sets)) if i not in [s["set"] for s in signed]]}
            self._close_commitments(case, f"approval {approval_id}")
            self._on_approved(case, row)
        case["state"]["pending"] = None
        case["status"] = "open"
        self.store.save_case(case)
        self._run(case)
        return {"status": "approved" if approve else "rejected"}

    def _on_approved(self, case, row):
        st = case["state"]
        if st.get("prd") and row["kind"] == "prd->ticketing":
            for e in self.ledger(case["id"]):
                if e["status"] == "proposed" and e["field"] != "_solution":
                    self._ledger_status(e["id"], "agreed", f"approved in PRD v{row['version']}")
            st["prd"]["approved_version"] = row["version"]
            st["prd"]["approvers"] = st["prd"].get("approvers", []) + [row["decided_by"]]
            self._learn_from_prd(case, row["decided_by"])

    # ---------------------------------------------------- commitments -----
    def _add_commitment(self, case, kind, awaiting, from_role, hours, on_overdue="remind"):
        sev = self.policy.severity.get(case["severity"], {})
        hours = min(hours, sev.get("reminder_hours") or hours)
        due = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.store.exec("INSERT INTO commitments VALUES (?,?,?,?,?,?,?,?,0,?)",
                        (new_id("COM"), case["id"], kind, awaiting, from_role, due, "open", on_overdue, now()))

    def _close_commitments(self, case, awaiting_prefix):
        self.store.exec("UPDATE commitments SET status='done' WHERE case_id=? AND awaiting LIKE ? AND status='open'",
                        (case["id"], awaiting_prefix + "%"))

    def tick(self, advance_hours: float = 0) -> list[dict]:
        """Follow-up engine timer: remind, then escalate overdue commitments."""
        at = (datetime.now(timezone.utc) + timedelta(hours=advance_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        actions = []
        for c in self.store.all("SELECT * FROM commitments WHERE status='open' AND due_at <= ?", (at,)):
            if c["reminders"] < 1:
                text = f"Reminder: {c['awaiting']} is overdue for case {c['case_id']}."
                self.store.notify(c["case_id"], "reminder", text, to_role=c["from_role"])
                self.store.exec("UPDATE commitments SET reminders=reminders+1 WHERE id=?", (c["id"],))
                actions.append({"commitment": c["id"], "action": "reminded", "role": c["from_role"]})
            else:
                text = f"Escalation: {c['awaiting']} still outstanding after a reminder (case {c['case_id']})."
                self.store.notify(c["case_id"], "escalation", text, to_role="admin")
                self.store.exec("UPDATE commitments SET status='escalated' WHERE id=?", (c["id"],))
                actions.append({"commitment": c["id"], "action": "escalated"})
            self.store.event(c["case_id"], "follow_up", "commitment_overdue", actions[-1])
        return actions

    # ====================================================== stage: intake
    def _stage_intake(self, case):
        st = case["state"]
        text = st["original_text"]
        if not st.get("intake_init"):
            st["intake_init"] = True
            facts = self.llm.extract_facts(text, self.settings.today, case_id=case["id"])
            for k, v in facts.items():
                if not k.startswith("_"):
                    self._add_fact(case, k, v, f"user:{case['requester']}", text=text)
            comp = kb.detect_component(text)
            st["component"] = comp
            vote = self.llm.classify_request(text, case_id=case["id"])
            asks = (vote and vote["type"] in ("feature", "enhancement") and not vote["malfunction_reported"]
                    and not kb.symptom_match(comp, text) and not clf.MALFUNCTION.search(text.lower()))
            st["causes"] = [] if (clf.is_request(text) or asks) else kb.causes_for(comp, text)
            self._add_tags(case, clf.text_tags(text))
            self._capability_check(case, text)      # triggered by the request's own wording only
            if vote and vote["type"] in ("feature", "enhancement") and kb.symptom_match(comp, text):
                self.store.event(case["id"], "intake", "llm_type_vote_ignored",
                                 {"vote": vote["type"], "reason": "text names a catalogued symptom of " + comp})
                vote = None
            if vote:   # weak, like one wording cue: product docs and measured evidence outweigh it
                self._add_tags(case, [{"target": vote["type"], "kind": "type", "dir": 1, "strength": "weak",
                                       "text": f"model reading of the request: '{vote['quote'][:100]}'", "source": "llm"}])
            self._duplicate_check(case, text)
            case["severity"] = self._severity(case)
            self.store.event(case["id"], "intake", "intake_started",
                             {"component": comp, "causes": [c["id"] for c in st["causes"]], "severity": case["severity"]})
            if case["severity"] in ("P0", "P1"):
                self.store.notify(case["id"], "severity_alert",
                                  f"{case['severity']} case opened: {text}", to_role="engineer")
            self._rescore(case, "initial read of the request (cheap first pass; not committed)")
        if case["relation"] == "duplicate":
            st["gathering_done"] = True
            return
        if st["budgets"]["question_rounds"] >= self.policy.budget("intake", "question_rounds"):
            st["assumptions"].append("Question budget reached; proceeding with marked assumptions")
            st["gathering_done"] = True
            return
        reentry = bool(st.get("gathering_done"))   # sent back by classify as uncertain
        questions = self._select_questions(case, stage="intake")
        if not questions and reentry and not st["committed"]:
            # Sent back by classify and nothing new to learn from tools: ask the
            # one question that separates the classes, else hand to a human.
            if "nature" not in {a["unknown_id"] for a in st["asked"]}:
                questions = [self._nature_unknown()]
            else:
                self._wait(case, {"kind": "triage"}, "I can't classify this confidently. A product owner or engineer "
                                                     "can set the type (override) and I'll continue from there.")
                return
        if questions:
            st["budgets"]["question_rounds"] += 1
            self._ask(case, questions)
        else:
            st["gathering_done"] = True
            self.store.event(case["id"], "intake", "gathering_complete",
                             {"facts": self._facts_of(st), "dropped": st["dropped"]})

    def _unknown(self, st, uid):
        for u in (kb.UNKNOWNS.get(st["component"] or "", []) + kb.UNKNOWNS["_generic"] + kb.UNKNOWNS["_product"]
                  + [self._nature_unknown()]):
            if u["id"] == uid:
                return u
        return None

    @staticmethod
    def _asked_rec(st, uid):
        recs = [a for a in st["asked"] if a["unknown_id"] == uid]
        return recs[-1] if recs else None

    def _explain_pending(self, case, pending):
        st = case["state"]
        lines = ["Sure, here is what I'm after and why:"]
        for uid in pending.get("unknowns", []):
            u = self._unknown(st, uid) or {}
            rec = self._asked_rec(st, uid) or {}
            why = u.get("why", "it changes what I check next")
            ex = f" ({u['example']})" if u.get("example") else ""
            lines.append(f"- {rec.get('question', u.get('question', uid))}\n  I need this because {why}{ex}. "
                         "If you don't know, just say so and I'll work from the data.")
        self.store.event(case["id"], "intake", "clarification_given", {"unknowns": pending.get("unknowns", [])})
        self._say(case, "\n".join(lines), {"pending": "question"})

    def _acknowledge_changes(self, case, before, facts):
        """A user fact changed after intake (a correction): say so, and test it against the evidence."""
        st = case["state"]
        now_f = self._facts_of(st)
        changed = [(k, before.get(k), now_f.get(k)) for k in ("date", "direction", "amount", "expected_source")
                   if k in facts and before.get(k) is not None and before.get(k) != now_f.get(k)]
        if not changed:
            return
        fmt = lambda v: f"{v:,.0f}" if isinstance(v, float) else str(v)  # noqa: E731
        msg = "Noted, I've updated: " + "; ".join(f"{k} {fmt(a)} -> {fmt(b)}" for k, a, b in changed) + "."
        clash = self._contradiction(st)
        if clash:
            msg += " " + clash
        elif st.get("measured") and "date" in [c[0] for c in changed] and now_f.get("date") != st["measured"]["date"]:
            msg += (f" My investigation covered {st['measured']['date']}; the change you describe is for "
                    f"{now_f['date']}, so I've flagged it for the engineer reviewing this case.")
        self.store.event(case["id"], case["requester"], "user_correction",
                         {"changed": [{"key": k, "old": a, "new": b} for k, a, b in changed]})
        self._say(case, msg)

    def _contradiction(self, st) -> str | None:
        """Compare what the user claims (higher/lower, amount) with what the data measured."""
        m, f = st.get("measured"), self._facts_of(st)
        if not m or f.get("date", m["date"]) != m["date"] or abs(m["gap"]) < 1:
            return None
        data_dir = "higher" if m["gap"] > 0 else "lower"
        ref = self._source_phrase(f.get("expected_source")) or "your figure"
        if f.get("direction") in ("higher", "lower") and f["direction"] != data_dir:
            return (f"That doesn't match the data: you said the dashboard is {f['direction']} than {ref}, but for "
                    f"{m['date']} it shows {m['dashboard']:,.0f} while the payments table gives {m['source']:,.0f}, "
                    f"so it is {data_dir} by {abs(m['gap']):,.0f}. I'm going with the data; if you were looking at a "
                    "different date or screen, tell me and I'll re-check.")
        amt = f.get("amount")
        if isinstance(amt, (int, float)) and amt and abs(abs(m["gap"]) - amt) > 0.25 * amt:
            return (f"You mentioned a difference of about {amt:,.0f}, but the gap I measured for {m['date']} is "
                    f"{abs(m['gap']):,.0f}. The rest may come from another source or date; worth checking your reference.")
        return None

    @staticmethod
    def _nature_unknown():
        return {"id": "nature", "fact": "nature", "required": False, "ask": "user",
                "question": "To route this correctly: is it (a) something that used to work and is now broken, "
                            "(b) a change to something you already have, or (c) a capability you don't have yet?",
                "why": "a broken feature goes to investigation, a change or new capability goes to product planning",
                "example": "e.g. 'it used to work until last week' or 'we don't have this today'",
                "predicted": [{"answer": "used to work", "tags": [("__type_bug", 1, "strong")]},
                              {"answer": "change existing", "tags": [("__type_enhancement", 1, "strong")]},
                              {"answer": "new capability", "tags": [("__type_feature", 1, "strong")]}]}

    NATURE_TYPE = {"broken": "bug", "change_existing": "enhancement", "new": "feature"}

    def _nature_tag(self, case, nature, strength, text):
        typ = self.NATURE_TYPE.get(nature)
        if typ:
            self._add_tags(case, [{"target": typ, "kind": "type", "dir": 1, "strength": strength,
                                   "text": f"Requester: {text[:120]}", "source": "user"}])

    def _select_questions(self, case, stage: str) -> list[dict]:
        """Information-gap model: tools first, then ask only questions whose
        predicted answers could change the decision (or required facts)."""
        st = case["state"]
        facts = self._facts_of(st)
        unknowns = list(kb.UNKNOWNS.get(st["component"] or "", []))
        if stage == "intake":
            unknowns = [u for u in unknowns if not u["id"].startswith("pm_")]
            if case["top_type"] in ("feature", "enhancement"):
                # "Add a team filter to the dashboard" was asked "which number looks wrong?"
                unknowns = [u for u in unknowns if u.get("ask") == "tool"]
            # Four tied types mean "no evidence", not "bug" (the first type in the list used to win the
            # tie, so "Can we get a mobile app?" was escalated as a bug). Ask how to route it first.
            evidence = any(t["kind"] == "type" and t["dir"] > 0 for t in st["tags"]) or any(c["score"] > 0 for c in st["causes"])
            if (not evidence and case["relation"] == "new" and not st["committed"]
                    and not kb.EVALUATORS.get(st["component"] or "")):     # tools can decide those
                nature_rec = self._asked_rec(st, "nature")
                if nature_rec is None or nature_rec.get("resolved") is False:
                    unknowns = [self._nature_unknown()]
            elif not st["committed"] and case["top_type"] not in ("bug", "config") and not st["component"]:
                unknowns.append(self._nature_unknown())
            if (case["top_type"] == "bug" and st["component"] not in kb.EVALUATORS and case["relation"] == "new"
                    and unknowns != [self._nature_unknown()]):
                unknowns += kb.UNKNOWNS["_generic"]   # no playbook: still gather what an engineer needs
        else:
            unknowns = [u for u in unknowns if u["id"].startswith("pm_")] or list(kb.UNKNOWNS["_product"])
        cands = []
        for u in unknowns:
            if u["fact"] in facts or u["id"] in st["dropped"]:
                continue
            rec = self._asked_rec(st, u["id"])
            if rec is not None:
                if rec.get("resolved", True):
                    continue
                if rec.get("followups", 0) >= 1:      # asked twice already: stop, record the gap
                    note = f"Could not get '{u['fact']}' from the requester after a follow-up; proceeding without it"
                    if note not in st["assumptions"]:
                        st["assumptions"].append(note)
                    continue
                cands.append((200, u))                # follow up on a partial / vague answer first
                continue
            if u["ask"] == "tool" and self.settings.tools_first:
                self._answer_with_tool(case, u)
                continue
            if u.get("required"):
                cands.append((100, u))
                continue
            if not self.settings.stopping_rule:
                cands.append((1, u))
                continue
            changes = self._predicted_changes(case, u)
            if changes == 0:
                st["dropped"].append(u["id"])
                self.store.event(case["id"], "intake", "question_dropped",
                                 {"unknown": u["id"], "question": u["question"],
                                  "why": "no predicted answer changes the top type, top cause or path"})
                continue
            cands.append((changes, u))
        cands.sort(key=lambda x: -x[0])
        # Product discovery goes one question at a time: the next question depends on the last answer,
        # and one free-text reply cannot be split between two open questions.
        return [u for _, u in cands[:1 if stage == "prd" else 2]]

    def _predicted_changes(self, case, u) -> int:
        st = case["state"]
        w = self.policy.classification.get("weights", {})
        shares, causes = clf.score(st, w)
        base = (clf.top_two(shares)[0][0], causes[0]["id"] if causes else None)
        n = 0
        for p in u.get("predicted", []):
            extra = []
            for target, d, s in p["tags"]:
                if target.startswith("__type_"):
                    extra.append({"target": target[7:], "kind": "type", "dir": d, "strength": s, "text": "hyp"})
                else:
                    extra.append({"target": target, "kind": "cause", "dir": d, "strength": s, "text": "hyp"})
            sh2, c2 = clf.score(st, w, extra)
            if (clf.top_two(sh2)[0][0], c2[0]["id"] if c2 else None) != base:
                n += 1
        return n

    def _answer_with_tool(self, case, u):
        comp = case["state"]["component"]
        if u["tool"] == "deploy_history":
            d = self._tool(case, "intake", "deploy_history", service=comp)
            if d is not None:
                latest = d["deploys"][0] if d["deploys"] else None
                val = f"{latest['id']} on {latest['ts'][:10]}: {latest['summary']}" if latest else "no deploys"
                self._add_fact(case, u["fact"], val, "tool:deploy_history")
        elif u["tool"] == "search_logs":
            ev = {"dialer": "call_rejected", "notifier": "whatsapp_send_failed"}.get(comp)
            d = self._tool(case, "intake", "search_logs", service=comp, event=ev)
            if d is not None and d["count"]:
                line = d["lines"][0]
                val = line.get("team") or f"{d['count']} failures ({line.get('error')})"
                self._add_fact(case, u["fact"], val, "tool:search_logs")
        self.store.event(case["id"], "intake", "answered_by_tool", {"unknown": u["id"], "tool": u["tool"]})
        if u["fact"] not in self._facts_of(case["state"]):
            case["state"]["dropped"].append(u["id"])

    def _ask(self, case, questions):
        st = case["state"]
        lines = []
        challenge = self._challenge(case)
        if challenge:
            lines.append(challenge)
        known = self._facts_of(st)
        user_facts = [f for f in st["facts"] if f["source"].startswith("user:") and not f.get("superseded_by")
                      and f["key"] in self.SUMMARY_KEYS
                      and not (f["key"] == "symptom" and st["component"] in kb.EVALUATORS)]
        if user_facts:
            lines.append("So far I have: " + "; ".join(self._fact_phrase(f["key"], f["value"]) for f in user_facts) + ".")
        tool_facts = [f for f in st["facts"] if f["source"].startswith("tool:") and not f.get("superseded_by")]
        if tool_facts and not st.get("tool_facts_shown"):
            st["tool_facts_shown"] = True
            lines.append("I checked first: " + "; ".join(f"{f['key']}: {f['value']}" for f in tool_facts) + ".")
        for q in questions:
            rec = self._asked_rec(st, q["id"])
            followup = rec is not None and rec.get("resolved") is False
            text = kb.compose_question(q, known)
            # Only fixed catalogue wording is sent for rephrasing: composed questions are already specific,
            # and a rewrite can drop a required part (seen live: "higher or lower" lost). Saves calls too.
            if isinstance(self.llm, ClaudeLLM) and text == q["question"] and not followup:
                text = self.llm.phrase_question(case["id"], text, json.dumps(known, default=str))
            if followup:
                text = f"One thing is still missing. {text}" + (f" ({q['example']})" if q.get("example") else "")
                rec.update(question=text, answer=None, resolved=None, followups=rec.get("followups", 0) + 1)
            else:
                st["asked"].append({"unknown_id": q["id"], "question": text, "answer": None, "ts": now()})
            lines.append(f"- {text}")
        self.store.event(case["id"], "intake", "questions_asked", {"unknowns": [q["id"] for q in questions]})
        self._add_commitment(case, "information", "answers from requester", "requester", 24)
        self._wait(case, {"kind": "question", "unknowns": [q["id"] for q in questions]}, "\n".join(lines))

    SUMMARY_KEYS = ("date", "direction", "amount", "expected_source", "team", "since", "affected_scope", "symptom")

    @staticmethod
    def _source_phrase(src):
        return {"bank statement": "the bank statement", "finance": "the finance figure", "report": "the report",
                "excel": "the Excel sheet"}.get(src, src)

    @staticmethod
    def _fact_phrase(k, v):
        if k == "direction":
            return f"dashboard is {v} than expected"
        if k == "amount" and isinstance(v, (int, float)):
            return f"difference about {v:,.0f}"
        if k == "expected_source":
            return f"compared with {Platform._source_phrase(v)}"
        return f"{k.replace('_', ' ')}: {v}"

    def _challenge(self, case) -> str | None:
        st = case["state"]
        t = st["original_text"].lower()
        m = kb.ABSOLUTES.search(t)
        if m and not st.get("absolute_challenged"):
            st["absolute_challenged"] = True
            evidence = ""
            if st["component"]:
                d = self._tool(case, "intake", "search_logs", service=st["component"], contains="error")
                if d is not None and d["count"] == 0:
                    evidence = f" The {st['component']} logs show no errors in this period, so it isn't failing outright."
            self.store.event(case["id"], "intake", "claim_challenged", {"claim": m.group(0)})
            return (f"You said \"{m.group(0)}\". I'll treat that as something to verify rather than assume.{evidence} "
                    "One concrete example will let me check it against the data.")
        if st["component"] == "notifier" and "not receiving" in t:
            d = self._tool(case, "intake", "search_logs", service="notifier", event="whatsapp_send_failed")
            if d is not None and d["count"] == 0:
                return "Logs show WhatsApp messages as delivered in this period, which conflicts with 'not receiving'. Could it be specific customers?"
        return None

    def _capability_check(self, case, text):
        st = case["state"]
        types = {t["target"] for t in st["tags"]}
        if not types & {"feature", "enhancement"} or (types & {"bug"} and st["component"] not in ("reports", "productivity")):
            return
        facts = self._facts_of(st)
        if facts.get("proposed_solution"):
            hits = self._tool(case, "intake", "knowledge_search", query="AI assist summarisation copilot") or {"results": []}
            if not hits["results"]:
                self._add_tags(case, [{"target": "feature", "kind": "type", "dir": 1, "strength": "strong",
                                       "text": "No existing AI-assist capability in product docs/code", "source": "knowledge_search"}])
                return
        caps = [c for c in kb.CAPABILITIES if any(k in text.lower() for k in c["keywords"])]
        if caps:
            txt = f"Existing capability: {caps[0]['title']}"
            self._add_tags(case, [{"target": "enhancement", "kind": "type", "dir": 1, "strength": "strong", "text": txt, "source": "product docs"},
                                  {"target": "feature", "kind": "type", "dir": -1, "strength": "strong", "text": txt + " (so not a new feature)", "source": "product docs"}])
        else:
            txt = "No matching existing capability"
            self._add_tags(case, [{"target": "feature", "kind": "type", "dir": 1, "strength": "strong", "text": txt, "source": "product docs"},
                                  {"target": "enhancement", "kind": "type", "dir": -1, "strength": "strong", "text": txt + " (nothing to enhance)", "source": "product docs"}])

    def _duplicate_check(self, case, text):
        st = case["state"]
        sims = self._similar(case, text, st["component"])["cases"]
        facts = self._facts_of(st)
        for c in sims:
            same_date = not facts.get("date") or not c["facts"].get("date") or facts.get("date") == c["facts"].get("date")
            if c["similarity"] >= 0.5 and same_date:   # verify on concrete signals, not text alone
                # A fix for it was already released: the same report again means the fix did not hold
                # or the bug came back, so investigate (it used to be closed as a duplicate).
                if c["status"] == "closed" or c.get("released"):
                    case["relation"] = "regression"
                    self.store.event(case["id"], "intake", "possible_regression", {"parent": c["id"]})
                else:
                    case["relation"] = "duplicate"
                    self.store.notify(c["id"], "watcher_added", f"{case['requester']} reported the same problem: {text}")
                case["parent_id"] = c["id"]
                self.store.event(case["id"], "intake", "duplicate_check",
                                 {"relation": case["relation"], "parent": c["id"], "similarity": c["similarity"]})
                return

    def _severity(self, case) -> str:
        t = case["state"]["original_text"].lower()
        comp = case["state"]["component"]
        if "down for everyone" in t or "outside allowed hours" in t:
            return "P0"
        if comp in ("dashboard", "notifier") and case["top_type"] != "feature":
            return "P1"        # money / customer communication at risk
        if comp == "dialer":
            return "P2"
        return "P3"

    # ==================================================== stage: classify
    def _stage_classify(self, case):
        st = case["state"]
        shares, causes = self._rescore(case, "classification step")
        if st["flags"].get("reclassify"):
            st["flags"]["reclassify"] = False
            msg = ("I've revisited my classification after investigating.\n" + clf.explain(st, shares, causes))
            self._say(case, msg)
            self.store.event(case["id"], "supervisor", "reclassified_after_evidence",
                             {"type": case["top_type"], "cause": (st.get("confirmed_cause") or {}).get("id")})
        elif not st.get("announced_class"):
            st["announced_class"] = True
            note = "" if st["committed"] or case["top_type"] in ("bug", "config") else " (not yet confident)"
            self._say(case, "Initial assessment" + note + ":\n" + clf.explain(st, shares, causes) +
                      ("\nI'll investigate before deciding the next action." if case["top_type"] in ("bug", "config") else ""))
        if (not st["committed"] and case["top_type"] not in ("bug", "config")
                and "nature" in [a["unknown_id"] for a in st["asked"]]):
            self._wait(case, {"kind": "triage"}, "I can't classify this confidently. A product owner or engineer can set the type with an override.")

    def _stage_duplicate(self, case):
        self._say(case, f"This matches open case {case['parent_id']}. I've linked it and added you as a watcher; "
                        "updates on that case will reach you.")
        case["state"]["flags"]["verification"] = "passed"

    # ================================================= stage: investigate
    def _stage_investigate(self, case):
        st = case["state"]
        st["flags"].pop("human_extended", None)     # the extension is used up once investigation restarts
        facts = self._facts_of(st)
        if not st.get("bug_statement"):
            st["bug_statement"] = {
                "expected": (f"User: {facts['expected_behaviour']}" if facts.get("expected_behaviour")
                             else f"Dashboard total matches {facts.get('expected_source')}" if facts.get("expected_source")
                             else "Behaviour defined by config/business rules" if st["component"] == "dialer"
                             else "(source of expected behaviour not stated)"),
                "actual": st["original_text"] + (f" ({facts.get('direction')} by {facts.get('amount'):,.0f})" if facts.get("amount") and facts.get("direction") else ""),
                "scope": f"date {facts.get('date', 'n/a')}, team {facts.get('team', 'n/a')}",
            }
            self.store.event(case["id"], "investigator", "bug_framed", st["bug_statement"])
        if st.get("confirmed_cause") and not st["flags"].get("reinvestigate"):
            return     # already confirmed (e.g. back from classify)
        st["flags"]["reinvestigate"] = False
        evaluator = kb.EVALUATORS.get(st["component"] or "")
        if not evaluator or not st["causes"]:
            if not st.get("generic_investigated"):
                st["generic_investigated"] = True
                self._generic_investigate(case, facts)
            if not st.get("reproduced"):
                st["budgets"]["tool_calls"] = max(st["budgets"]["tool_calls"], self.policy.budget("investigate", "tool_calls"))
                note = "No playbook for this issue and it could not be reproduced; escalating with what was found"
                if note not in st["assumptions"]:
                    st["assumptions"].append(note)
                return
            evaluator = lambda *_: []       # noqa: E731  (the reproduction tags are already recorded)
        facts["_candidates"] = [c["id"] for c in st["causes"]]
        if st["component"] == "dashboard" and not facts.get("date"):
            note = "Assumed the reported date is yesterday (user did not say)"
            if note not in st["assumptions"]:
                st["assumptions"].append(note)
        t = lambda tool, **a: self._tool(case, "investigator", tool, **a)  # noqa: E731
        tags = evaluator(t, facts, self.settings.today)
        if facts.get("_measured"):
            st["measured"] = facts["_measured"]
            clash = self._contradiction(st)
            if clash and clash not in st["assumptions"]:
                st["assumptions"].append(clash)
                self.store.event(case["id"], "investigator", "user_claim_contradicted", {"measured": st["measured"]})
                self._say(case, clash)
        tags = self._llm_retag(case, tags)
        self._add_tags(case, tags)
        for tg in tags:
            if tg["source"] != "user":
                self._add_fact(case, f"evidence:{tg['target']}:{abs(hash(tg['text'])) % 10000}", tg["text"], f"tool:{tg['source']}")
        st["investigated"] = True
        shares, causes = self._rescore(case, "investigation evidence", actor="investigator")
        confirmed = clf.cause_confirmed(causes)
        if confirmed and not st.get("consistency_failed"):
            entry_type = (st["classification_history"][-2]["to"] if len(st["classification_history"]) > 1 else None)
            st["confirmed_cause"] = {k: confirmed[k] for k in ("id", "label", "implies", "resolution", "score")} | \
                                    {"playbook": confirmed.get("playbook"), "runbook": confirmed.get("runbook")}
            self.store.event(case["id"], "investigator", "cause_confirmed", st["confirmed_cause"])
            initial = st["classification_history"][0]["to"] if st["classification_history"] else None
            if confirmed["implies"] != initial and not st.get("reclassified_once"):
                st["reclassified_once"] = True
                st["flags"]["reclassify"] = True
            if confirmed["resolution"] == "explain":
                case["severity"] = "P3"
        else:
            st["budgets"]["tool_calls"] = max(st["budgets"]["tool_calls"], self.policy.budget("investigate", "tool_calls"))
            self.store.event(case["id"], "investigator", "no_confirmed_cause",
                             {"top": [(c["id"], c["score"]) for c in causes[:3]]})

    def _generic_investigate(self, case, facts):
        """No playbook: investigate through the authorised integrations anyway (docs and rules, code,
        logs, database), then let the test runner decide whether the leading hypothesis reproduces."""
        st, cid, comp = case["state"], case["id"], case["state"]["component"]
        t = lambda tool, **a: self._tool(case, "investigator", tool, **a)  # noqa: E731
        terms = kb.search_terms(st["original_text"], facts)
        obs = []
        if comp:   # business context: what the product is supposed to do
            for k in (t("knowledge_search", query=f"{comp} {' '.join(terms)}") or {"results": []})["results"][:2]:
                obs.append(f"Docs - {k['title']}: {k['body']}")
            for r in (t("read_rules", component=comp) or {"rules": []})["rules"][:3]:
                obs.append(f"Business rule: {json.dumps(r, default=str)[:200]}")
            if st["bug_statement"]["expected"].startswith("(") and obs:
                st["bug_statement"]["expected"] = f"As documented: {obs[0].split(': ', 1)[-1][:200]}"
        hits = []
        for term in terms[:3]:
            hits += (t("code_search", term=term) or {"hits": []})["hits"]
        if hits:
            obs.append("Code matches: " + "; ".join(f"{h['file']}:{h['line']} `{h['text'][:70]}`" for h in hits[:5]))
        path = kb.COMPONENT_FILES.get(comp or "")
        if not path and hits:
            files = [h["file"] for h in hits]
            path = max(set(files), key=files.count)
        src = (t("read_source", file=path) or {}).get("source") if path else None
        if src:
            obs.append(f"Read {path} ({len(src.splitlines())} lines)")
        logs = []
        # "error" across every service only adds unrelated noise when the component is unknown
        for term in terms[:2] + (["error"] if comp else []):
            r = t("search_logs", service=comp, contains=term) if comp else t("search_logs", contains=term)
            logs += [ln for ln in (r or {"lines": []})["lines"] if ln not in logs]
        obs.append(f"Logs: {len(logs)} matching line(s)" + (": " + "; ".join(
            f"{ln['ts']} {ln.get('level')} {ln.get('event')}" for ln in logs[:3]) if logs else
            f" for {terms[:2]} (no logged failure)"))
        tables = (t("query_db", sql="SELECT name FROM sqlite_master WHERE type='table'") or {"rows": []})["rows"]
        if tables:
            obs.append("Database tables available: " + ", ".join(r["name"] for r in tables))
        st["investigation_notes"] = obs
        for i, o in enumerate(obs):
            self._add_fact(case, f"evidence:investigation:{i}", o[:300], "tool:investigation")
        self.store.event(cid, "investigator", "generic_investigation", {"terms": terms, "file": path, "findings": len(obs)})
        if not path or not src:
            st["assumptions"].append("Could not locate the code for this behaviour")
            return
        st["target_file"] = path
        learned = self._learned_fix(case, path)
        if learned and self._reproduce_learned(case, learned):
            return
        if not isinstance(self.llm, ClaudeLLM):
            st["assumptions"].append("Offline mode cannot write a reproducing test for an issue without a playbook; "
                                     "the findings go to the engineer")
            return
        self._reproduce(case, path, src, obs)

    def _reproduce(self, case, path, src, obs):
        """The model proposes a hypothesis and a test; the runner decides. Three tries at most."""
        import ast
        st, cid = case["state"], case["id"]
        st["repro_attempts"] = []
        rp, feedback = "tests/test_repro_observed_defect.py", None
        workspace_prepare(self.settings, cid)
        for _ in range(3):
            try:
                d = self.llm.diagnose(cid, st["bug_statement"], path, src, obs, feedback)
                d["repro_test"] = re.sub(r"^```(?:python)?\s*\n|\n```\s*$", "", d["repro_test"].strip())
            except Exception as e:
                self.store.event(cid, "investigator", "llm_diagnose_failed", {"error": str(e)[:200]})
                st["repro_attempts"].append(f"model unavailable: {str(e)[:120]}")
                return
            try:
                tree = ast.parse(d["repro_test"])
                ok = any(isinstance(x, ast.FunctionDef) and x.name.startswith("test_") for x in ast.walk(tree))
                why = "it defines no test_ function"
            except SyntaxError as e:
                ok, why = False, f"SyntaxError: {e.msg} at line {e.lineno}"
            if not ok:
                feedback = f"repro_test was not usable: {why}. Return only Python source, no markdown fences."
                st["repro_attempts"].append(f"'{d['hypothesis'][:120]}': {feedback}")
                continue
            self.gw.call(case, "fixer", "workspace_write", {"case_id": cid, "edits": [{"path": rp, "create": d["repro_test"]}]})
            r = self.gw.call(case, "fixer", "run_tests", {"case_id": cid, "select": [rp]})
            out = r["data"] if r["ok"] else {"failed": [], "passed": [], "output": r.get("error", "")}
            failed_assert = out["failed"] and "AssertionError" in out["output"] and "ERROR " not in out["output"]
            if failed_assert:
                hyp = " ".join(d["hypothesis"].split())[:200]
                rules = (self._tool(case, "investigator", "read_rules", component=st["component"]) or {"rules": []})["rules"]
                report = dict(st["bug_statement"], user_said=[st["original_text"]] + [a.get("answer") or "" for a in st["asked"]])
                try:   # two independent reviews; both must accept (fail closed)
                    fail_txt = "\n".join(ln for ln in out["output"].splitlines() if "Error" in ln or ln.startswith("E "))[-600:]
                    runs = [self.llm.check_repro(cid, report, rules, hyp, d["repro_test"], fail_txt) for _ in range(2)]
                    for r in runs:
                        r["conflicting_rule"] = ClaudeLLM.violated_rule(r)
                    no = next((r for r in runs if r["conflicting_rule"] or not r.get("shows_reported_problem")), None)
                    chk = no or runs[0]
                except Exception as e:      # fail closed: no independent check, no reproduction
                    chk = {"shows_reported_problem": False, "conflicting_rule": None, "reason": f"check unavailable: {e}"[:150]}
                self.store.event(cid, "investigator", "repro_checked", chk)
                if chk.get("conflicting_rule"):
                    feedback = (f"REJECTED: the test expects behaviour that violates business rule {chk['conflicting_rule']} "
                                f"({chk['reason'][:150]}). Do not change rule-governed behaviour; reproduce the reported symptom.")
                    st["repro_attempts"].append(f"'{hyp[:120]}': test fails, but rejected - conflicts with {chk['conflicting_rule']}")
                    continue
                if not chk.get("shows_reported_problem"):
                    feedback = f"REJECTED: the failing test is not the reported problem ({chk['reason'][:150]})."
                    st["repro_attempts"].append(f"'{hyp[:120]}': test fails, but rejected - not the reported problem "
                                                f"({chk['reason'][:100]})")
                    continue
            if failed_assert:
                first = next((ln for ln in out["output"].splitlines() if "AssertionError" in ln), "")[-160:]
                st["repro_attempts"].append(f"'{hyp}': reproduced ({first.strip()})")
                st["causes"] = [c for c in st["causes"] if c["id"] != "observed_defect"] + [
                    {"id": "observed_defect", "label": hyp, "implies": "bug", "resolution": "fix",
                     "playbook": None, "runbook": None, "score": 0}]
                self._add_tags(case, [
                    {"target": "observed_defect", "kind": "cause", "dir": 1, "strength": "strong",
                     "text": f"Reproduced: {rp} fails on the current code ({first.strip()[:100]})", "source": "run_tests"},
                    {"target": "observed_defect", "kind": "cause", "dir": 1, "strength": "weak",
                     "text": f"Code reading: {hyp}", "source": "read_source+llm"}])
                st["repro_test"], st["reproduced"] = d["repro_test"], True
                self.store.event(cid, "investigator", "reproduced", {"hypothesis": hyp, "test": rp})
                return
            feedback = ("the test PASSES on the current code, so it does not reproduce the report" if out.get("passed")
                        and not out["failed"] else "the test errored instead of failing an assertion: "
                        + out["output"][-300:])
            st["repro_attempts"].append(f"'{d['hypothesis'][:120]}': not reproduced ({feedback[:120]})")
        self.store.event(cid, "investigator", "not_reproduced", {"attempts": st["repro_attempts"]})

    def _llm_retag(self, case, tags):
        """LLM mode: re-tag observations N times; disagreement blocks commitment."""
        if not isinstance(self.llm, ClaudeLLM) or not tags or not getattr(self.llm, "retag", True):
            return tags
        st = case["state"]
        decisive = [t for t in tags if t["dir"] > 0 and t["strength"] == "strong" and t["source"] != "user"]
        if decisive:
            # A code-computed, quantitative match (e.g. "gap equals the reversed payments") already
            # decides it. Seen live: a small model re-tagging this disagreed with itself and blocked a
            # correct diagnosis. The model is consulted only when the evidence is not decisive.
            self.store.event(case["id"], "investigator", "llm_retag_skipped",
                             {"reason": "decisive tool evidence", "evidence": decisive[0]["text"][:160]})
            return tags
        obs = [t["text"] for t in tags]
        runs = []
        try:
            for _ in range(int(self.policy.classification.get("consistency_runs", 3))):
                runs.append(self.llm.tag_evidence(case["id"], st["causes"], obs))
        except Exception as e:  # provider down -> keep deterministic tags
            self.store.event(case["id"], "investigator", "llm_fallback", {"error": str(e)[:200]})
            return tags
        tops = []
        for r in runs:
            sc = {}
            for x in r:
                sc[x["cause_id"]] = sc.get(x["cause_id"], 0) + x["dir"] * (3 if x["strength"] == "strong" else 1)
            tops.append(max(sc, key=sc.get) if sc else None)
        if len(set(tops)) > 1:
            st["consistency_failed"] = True
            self.store.event(case["id"], "investigator", "consistency_disagreement", {"tops": tops})
            return tags
        out = []
        for x in runs[0]:
            if 0 <= x["observation_index"] < len(tags) and x["dir"] != 0:
                base = tags[x["observation_index"]]
                out.append(dict(base, target=x["cause_id"], dir=x["dir"], strength=x["strength"], source=base["source"] + "+llm"))
        return out or tags

    # ========================================================= stage: fix
    def _stage_fix(self, case):
        st = case["state"]
        cause = st["confirmed_cause"]
        pb = kb.PLAYBOOKS.get(cause.get("playbook") or "")
        budget = self.policy.budget("fix", "attempts")
        cid = case["id"]
        workspace_prepare(self.settings, cid)
        repro_path = f"tests/test_repro_{cause['id']}.py"
        while len(st["fix"]["attempts"]) < budget:
            tried = {a["hypothesis"] for a in st["fix"]["attempts"]}
            cand, repro_src = self._next_candidate(case, pb, tried)
            if cand is None:
                self.store.event(cid, "fixer", "no_more_candidates", {})
                st["fix"]["attempts"].append({"n": len(st["fix"]["attempts"]) + 1, "hypothesis": "(none left)",
                                              "outcome": "exhausted", "suite_green": False})
                break
            attempt = {"n": len(st["fix"]["attempts"]) + 1, "hypothesis": cand["hypothesis"], "ts": now()}
            # 1. reproducing test must FAIL on the base commit (checked by the runner)
            if self.settings.test_first_guard:
                self.gw.call(case, "fixer", "workspace_write", {"case_id": cid, "edits": [{"path": repro_path, "create": repro_src}]})
                for e in cand["edits"]:
                    workspace_reset_file(self.settings, cid, e["path"])
                base = self.gw.call(case, "fixer", "run_tests", {"case_id": cid, "select": [repro_path]})
                attempt["repro_failed_on_base"] = bool(base["ok"] and not base["data"]["green"])
                if not attempt["repro_failed_on_base"]:
                    attempt.update(outcome="contradicts", note="reproducing test passes on base: cause not reproduced")
                    st["fix"]["attempts"].append(attempt)
                    self._refute(case, attempt)
                    return
            # 2. smallest patch (gateway enforces path allowlist / no test edits)
            for e in cand["edits"]:
                workspace_reset_file(self.settings, cid, e["path"])
            edits = [] if self.fixer_mode == "sabotage" else cand["edits"]
            w = self.gw.call(case, "fixer", "workspace_write", {"case_id": cid, "edits": edits}) if edits else {"ok": True}
            if not w["ok"]:
                attempt.update(outcome="patch_rejected", error=w.get("error"), suite_green=False)
                st["fix"]["attempts"].append(attempt)
                continue
            # 3. run repro + full suite in a subprocess with a time limit
            if self.settings.test_first_guard:
                r = self.gw.call(case, "fixer", "run_tests", {"case_id": cid, "select": [repro_path]})
                attempt["repro_passed_with_fix"] = bool(r["ok"] and r["data"]["green"])
            full = self.gw.call(case, "fixer", "run_tests", {"case_id": cid})
            data = full["data"] if full["ok"] else {"green": False, "failed": ["<runner unavailable>"]}
            attempt["suite_green"] = data["green"]
            attempt["failed_tests"] = data["failed"]
            attempt["edits"] = cand["edits"]
            if data["green"] and attempt.get("repro_passed_with_fix", True):
                attempt["outcome"] = "green"
            elif self.settings.test_first_guard and not attempt.get("repro_passed_with_fix"):
                attempt["outcome"] = "patch_wrong"     # cause right, patch wrong -> adjust fix
            else:
                attempt["outcome"] = "contradicts"     # other tests break -> cause incomplete
            st["fix"]["attempts"].append(attempt)
            self.store.event(cid, "fixer", "fix_attempt", {k: v for k, v in attempt.items() if k != "edits"})
            if attempt["outcome"] == "green":
                return
            if attempt["outcome"] == "contradicts":
                self._refute(case, attempt)
                return
        self.store.event(cid, "fixer", "fix_budget_exhausted", {"attempts": len(st["fix"]["attempts"])})

    def _next_candidate(self, case, pb, tried):
        if pb:
            for c in pb["candidates"]:
                if c["hypothesis"] not in tried:
                    return c, pb["repro_test"]
            return None, None
        lf = case["state"].get("learned_fix")
        if lf:
            hyp = f"Learned from {lf['source_case']}: {lf['hypothesis'][:150]}"
            if hyp not in tried:
                return {"hypothesis": hyp, "edits": lf["edits"]}, lf["repro_test"]
        if isinstance(self.llm, ClaudeLLM):
            st = case["state"]
            path = st.get("target_file") or "collections_app/dashboard.py"
            src = (self.settings.workspaces / case["id"] / path).read_text(encoding="utf-8")
            extra = {"path": path, "repro": st.get("repro_test")} if st.get("target_file") else {}
            last = st["fix"]["attempts"][-1] if st["fix"]["attempts"] else None
            feedback = json.dumps({k: v for k, v in last.items() if k != "edits"}, default=str) if last else None
            for _ in range(2):      # one free re-ask on a malformed proposal, before it costs a fix attempt
                try:
                    p = self.llm.propose_patch(case["id"], src, st["confirmed_cause"]["label"], feedback, **extra)
                    if st.get("repro_test"):
                        p["repro_test"] = st["repro_test"]      # already shown by the runner to fail on base
                except Exception as e:
                    self.store.event(case["id"], "fixer", "llm_patch_failed", {"error": str(e)[:200]})
                    return None, None
                probs = patch_problems(src, p)
                if not probs:
                    hyp = " ".join(p["hypothesis"].split())[:200]
                    return {"hypothesis": f"LLM: {hyp}",
                            "edits": [{"path": path, "old": p["old"], "new": p["new"]}]}, p["repro_test"]
                self.store.event(case["id"], "fixer", "llm_patch_malformed", {"problems": probs})
                feedback = json.dumps({"previous_proposal_rejected_before_testing": probs})
        return None, None

    def _refute(self, case, attempt):
        """Read the failure: it refutes the patch hypothesis, not necessarily the cause."""
        st = case["state"]
        failed = ", ".join(attempt.get("failed_tests") or []) or attempt.get("note", "")
        note = f"Fix attempt {attempt['n']} ('{attempt['hypothesis']}') failed: {failed}"
        if "partial_refund" in failed:
            note += " -> partial refunds also use the reversed flag; the reversal hypothesis was incomplete"
        self._add_fact(case, f"fix_failure_{attempt['n']}", note, "tool:run_tests")
        st["assumptions"].append(note)
        st["flags"]["reinvestigate"] = True
        if attempt.get("repro_failed_on_base") is False:
            st["confirmed_cause"] = None    # could not reproduce -> not a confirmed cause
        self.store.event(case["id"], "fixer", "hypothesis_refuted", {"note": note})
        self._say(case, f"My fix attempt {attempt['n']} did not pass the tests ({failed}). I'm revisiting the hypothesis "
                        "instead of retrying blindly.")

    # ====================================================== stage: open_pr
    def _stage_open_pr(self, case):
        st = case["state"]
        cause = st["confirmed_cause"]
        ev = [t["text"] for t in st["tags"] if t["target"] == cause["id"] and t["dir"] > 0]
        attempts = "\n".join(f"{a['n']}. {a['hypothesis']} -> {a['outcome']} (failed: {a.get('failed_tests')})"
                             for a in st["fix"]["attempts"])
        bs = st["bug_statement"]
        if st["component"] == "dashboard" and not st.get("target_file"):
            risk = "Aggregation change; affects dashboard totals historically shown."
            verify = "Compare dashboard daily total against direct IST query for the reported date."
        else:
            f = st.get("target_file") or kb.COMPONENT_FILES.get(st["component"] or "", "the changed module")
            risk = f"Behaviour change in {f}; callers of the changed function are affected. Review the diff below."
            verify = f"Re-run the reported scenario: {bs['actual'][:120]}. The reproducing test guards it from now on."
        body = (f"## Bug statement\n- Expected: {bs['expected']}\n- Actual: {bs['actual']}\n- Scope: {bs['scope']}\n\n"
                f"## Root cause\n{cause['label']}\n\n## Evidence\n" + "\n".join(f"- {e}" for e in ev) +
                f"\n\n## Reproducing test\n`tests/test_repro_{cause['id']}.py` (fails on base, passes with fix; verified by runner)\n\n"
                f"## Attempts\n{attempts}\n\n## Risk\n{risk}\n\n## How to verify after release\n{verify}\n\n"
                + (f"## Investigation\n" + "\n".join(f"- {o[:200]}" for o in st.get("investigation_notes", [])) + "\n\n"
                   if st.get("investigation_notes") else "") +
                f"Case: {case['id']}. Production deployment is outside the agent's permissions; a human merges and releases.")
        try:
            from .tools import read_rules
            rules = [r for r in read_rules(self.settings, st["component"])["rules"] if r.get("owner_role") == "compliance"]
        except Exception:
            rules = []
        if rules:
            ids = ", ".join(r["id"] for r in rules)
            body += (f"\n\n## Sign-off required\nThis code is governed by {ids} (owner: compliance). "
                     "Merge needs Compliance sign-off in addition to engineer review.")
            st["pr_signoff"] = [r["id"] for r in rules]
        r = self.gw.call(case, "fixer", "open_pr", {"case_id": case["id"], "title": f"Fix: {cause['label']}", "body": body})
        st["pr"] = r["data"] if r["ok"] else {"error": r.get("error")}
        self.store.notify(case["id"], "pr_review", f"PR ready for review: {st['pr'].get('pr')}", to_role="engineer")
        if st.get("pr_signoff"):
            self.store.notify(case["id"], "pr_signoff", f"PR {st['pr'].get('pr')} changes code governed by "
                              f"{', '.join(st['pr_signoff'])}; Compliance sign-off needed", to_role="compliance")
        self._add_commitment(case, "delivery", "PR review/merge", "engineer", 24)
        self._say(case, f"Root cause found: {cause['label']}. I reproduced it with a failing test, fixed it, and the "
                        f"full test suite passes. Pull request {st['pr'].get('pr')} is waiting for engineer review. I'll verify "
                        "the numbers after it is released.")

    def signoff_pr(self, cid: str, user: str) -> dict:
        u = self.user(user)
        if u["role"] not in ("compliance", "admin"):
            raise PlatformError("only compliance can sign off a rule-governed PR")
        case = self._case(cid)
        if not case["state"].get("pr_signoff"):
            raise PlatformError("this PR does not need a sign-off")
        case["state"]["signed_off_by"] = user
        self.store.event(cid, user, "pr_signed_off", {"rules": case["state"]["pr_signoff"]})
        self.store.save_case(case)
        return {"signed_off_by": user}

    def merge_pr(self, cid: str, user: str) -> dict:
        u = self.user(user)
        if "merge_pr" not in self.rbac["roles"][u["role"]]["can"] and u["role"] != "admin":
            self.store.event(cid, user, "merge_denied", {"role": u["role"]})
            raise PlatformError("only engineers can merge and release")
        case = self._case(cid)
        if not case["state"].get("pr"):
            raise PlatformError("no PR on this case")
        need = case["state"].get("pr_signoff")
        if need and not case["state"].get("signed_off_by"):
            self.store.event(cid, user, "merge_denied", {"reason": "compliance sign-off missing", "rules": need})
            raise PlatformError(f"merge refused: this PR changes code governed by {', '.join(need)}; "
                                "Compliance must sign off first")
        try:
            released = merge_pr_to_deployed(self.settings, cid)
        except ToolError as e:
            self.store.event(cid, user, "merge_refused", {"reason": str(e)})
            raise PlatformError(f"merge refused: {e}")
        self.store.event(cid, user, "released", released)
        self.gw.invalidate(cid)
        case["state"]["flags"]["merged"] = True
        self._close_commitments(case, "PR review")
        self.store.event(cid, user, "pr_merged_and_released", {"pr": case["state"]["pr"].get("pr")})
        self._learn_from_merge(case, user)
        case["state"]["pending"] = None
        case["status"] = "open"
        self.store.save_case(case)
        self._run(case)
        return {"merged": True}

    # ================================================ stage: config change
    def _stage_config_change(self, case):
        st = case["state"]
        if st.get("config_diff"):
            return
        cause = st["confirmed_cause"]
        facts = self._facts_of(st)
        team = facts.get("team")
        cfg = {r["key"]: r for r in (self._tool(case, "investigator", "read_config") or {"config": []})["config"]}
        rules = (self._tool(case, "investigator", "read_rules") or {"rules": []})["rules"]
        if cause["id"] == "team_window_misconfigured":
            key = f"calling_window_end.{team}"
            allowed = next((r["value_end"] for r in rules if r["scope"] == team), "19:00")
            d = {"action": f"Set {key} from {cfg.get(key, {}).get('value')} to {allowed}", "key": key,
                 "current": cfg.get(key, {}).get("value"), "proposed": allowed, "scope": team,
                 "source": "business rule for team", "owner_role": cfg.get(key, {}).get("owner_role", "team_lead"),
                 "regulatory": True}
        elif cause["id"] == "pacing_low":
            key = "dialer_pacing_ratio.team_b"
            d = {"action": f"Set {key} from {cfg.get(key, {}).get('value')} to 2.5", "key": key,
                 "current": cfg.get(key, {}).get("value"), "proposed": "2.5", "scope": "team_b",
                 "source": "documented default dialer_pacing_ratio=2.5", "owner_role": cfg.get(key, {}).get("owner_role", "team_lead"),
                 "regulatory": False}
        else:
            rb = cause.get("runbook")
            d = {"action": f"Runbook: {kb.RUNBOOKS.get(rb, cause['label'])}", "key": rb, "current": None,
                 "proposed": None, "scope": "global", "source": "runbook", "owner_role": "engineer", "regulatory": False}
        st["config_diff"] = d
        self.store.event(case["id"], "investigator", "config_diff_prepared", d)
        self._say(case, f"This is a configuration/operational issue, not a code bug: {cause['label']}.\n"
                        f"Proposed change: {d['action']} (scope {d['scope']}; source: {d['source']}). "
                        f"It needs approval from the owner ({d['owner_role']}" + (" and Compliance" if d["regulatory"] else "") + ").")

    def config_applied(self, cid: str, user: str) -> dict:
        """HUMAN action: the owner applied the approved diff in production."""
        case = self._case(cid)
        d = case["state"].get("config_diff") or {}
        u = self.user(user)
        if u["role"] not in (d.get("owner_role"), "admin", "engineer"):
            raise PlatformError("only the config owner can record a production change")
        case["state"]["flags"]["prod_applied"] = True
        self.gw.invalidate(cid)
        self._close_commitments(case, "production change")
        self.store.event(cid, user, "production_change_applied_by_human", d)
        case["state"]["pending"] = None
        case["status"] = "open"
        self.store.save_case(case)
        self._run(case)
        return {"ok": True}

    # ===================================================== stage: explain
    def _stage_explain(self, case):
        st = case["state"]
        shares, causes = clf.score(st, self.policy.classification.get("weights", {}))
        rule = next((t["text"] for t in st["tags"] if t["target"] == st["confirmed_cause"]["id"] and t["strength"] == "strong" and t["dir"] > 0), "")
        self._say(case, "The system is working as designed - this is not a bug.\n"
                        f"{st['confirmed_cause']['label']}.\nEvidence: {rule}\n"
                        "If you need different behaviour, that is an enhancement that needs the rule owner's sign-off.")

    # ========================================================= stage: prd
    def _stage_prd(self, case):
        st = case["state"]
        comp = st["component"]
        if not st.get("prd_grounded"):
            st["prd_grounded"] = True
            self._pm_ground(case)
            facts = self._facts_of(st)
            if facts.get("proposed_solution"):
                self._ledger_add(case, comp or "general", "_solution", f"Proposed solution: {facts['proposed_solution']}",
                                 "proposed", case["requester"], case["requester_role"], "proposed")
            if comp == "productivity":
                act = self._tool(case, "pm", "agent_activity") or {"activity": []}
                for a in act["activity"]:
                    self._add_fact(case, f"activity_{a['team']}",
                                   f"{a['team']}: {a['calls_per_day']} calls/day, wrap-up {a['wrap_min']} min "
                                   f"({a['wrap_min'] / a['shift_min']:.0%} of shift), idle {a['idle_min']} min "
                                   f"({a['idle_min'] / a['shift_min']:.0%}), PTP {a['ptp_per_day']}/day", "tool:agent_activity")
                st["activity"] = act["activity"]
            if comp == "reports":
                code = self._tool(case, "pm", "code_search", term="def export_csv") or {"hits": []}
                if code["hits"]:
                    self._add_fact(case, "existing_export", f"Existing export: {code['hits'][0]['file']}:{code['hits'][0]['line']}", "tool:code_search")
                kbr = self._tool(case, "pm", "knowledge_search", query="reports export phone masked") or {"results": []}
                for r in kbr["results"][:1]:
                    self._add_fact(case, "rule_reports", r["body"], f"knowledge:{r['id']}")
            linked = self._tool(case, "pm", "knowledge_search", query="dialer slow idle team") or {"results": []}
            for r in linked["results"]:
                if r["kind"] == "open_case" and comp == "productivity":
                    self._add_fact(case, "linked_open_case", f"{r['title']} ({r['source']}): {r['body']}", f"knowledge:{r['id']}")
        if st["budgets"].get("pm_rounds", 0) < self.policy.budget("prd", "question_rounds"):
            qs = self._select_questions(case, stage="prd")
            if qs:
                st["budgets"]["pm_rounds"] = st["budgets"].get("pm_rounds", 0) + 1
                intro = self._pm_challenge(case)
                if st["budgets"]["pm_rounds"] > 1:
                    intro = ""                     # the data and framing were shown with the first question
                lines = []
                for q in qs:
                    rec = self._asked_rec(st, q["id"])
                    if rec is not None and rec.get("resolved") is False:      # follow-up, not a new question
                        rec.update(followups=rec.get("followups", 0) + 1, answer=None)
                        lines.append(f"{rec.get('weak_reason') or 'One thing is still missing.'} {q['question']}"
                                     + (f" (for example: {q['example']})" if q.get("example") else ""))
                        intro = ""
                    else:
                        st["asked"].append({"unknown_id": q["id"], "question": q["question"], "answer": None, "ts": now()})
                        lines.append(q["question"])
                qs_text = "\n".join(f"- {x}" for x in lines)
                self._add_commitment(case, "information", "answers from requester", "requester", 24)
                self._wait(case, {"kind": "question", "unknowns": [q["id"] for q in qs]},
                           (intro + "\n" if intro else "") + qs_text)
                return
        if not st.get("prd") or st["flags"].pop("prd_redraft", False):
            self._draft_prd(case)

    def _pm_challenge(self, case) -> str:
        st = case["state"]
        f = self._facts_of(st)
        parts = []
        if f.get("proposed_solution"):
            parts.append("Before deciding on an AI solution, I want to pin down the problem it should solve. I've recorded "
                         "'use AI' as a proposed solution, not as the requirement.")
        acts = [v for k, v in f.items() if k.startswith("activity_")]
        if acts:
            parts.append("From agent activity data: " + "; ".join(acts) + ".")
        if f.get("linked_open_case"):
            parts.append("There is also an open case that may explain part of the idle time: " + f["linked_open_case"].split(":")[0] + ".")
        if f.get("rule_reports"):
            parts.append("Note: " + f["rule_reports"])
        if not f.get("proposed_solution") and not st.get("pm_challenged"):
            st["pm_challenged"] = True
            parts.append(f"You asked for: \"{st['original_text']}\". I've recorded that as the proposed solution, "
                         "not yet as the requirement, so we can check it solves the real problem and compare it with "
                         "alternatives.")
            found = [str(v) for k, v in f.items() if k.startswith(("existing_capability:", "data_gap:", "rule:"))]
            if found:
                parts.append("What I found first: " + "; ".join(found[:3]) + ".")
        return " ".join(parts) or "To turn this into a requirement I need a few things only you know:"

    def _draft_prd(self, case):
        st = case["state"]
        f0 = self._facts_of(st)
        self._pm_data_check(case, " ".join(str(f0.get(k, "")) for k in ("business_problem", "affected_users", "expected_outcome")).lower())
        f = self._facts_of(st)
        comp = st["component"]
        reqs, options, metrics, edge, openq = [], [], [], [], []
        if comp == "productivity":
            acts = st.get("activity") or []
            wrap = max((a["wrap_min"] / a["shift_min"] for a in acts), default=0)
            idle_team = max(acts, key=lambda a: a["idle_min"])["team"] if acts else None
            options = [
                {"id": "O1", "name": "AI call summaries + auto disposition codes", "impact": f"cuts wrap-up (now up to {wrap:.0%} of shift)",
                 "effort": "M", "risk": "wrong summaries; recording consent", "deps": "call recordings, speech-to-text"},
                {"id": "O2", "name": f"Fix dialer pacing for {idle_team}", "impact": "cuts idle time; no AI needed",
                 "effort": "S", "risk": "over-dialling / abandoned calls", "deps": "linked open dialer case"},
                {"id": "O3", "name": "AI account prioritisation", "impact": "more collected per call", "effort": "L",
                 "risk": "bias, explainability", "deps": "payment history model"},
                {"id": "O4", "name": "Agent-assist prompts during calls", "impact": "PTP rate", "effort": "L", "risk": "distraction", "deps": "real-time ASR"},
            ]
            metric = f.get("target_metric", "calls per hour")
            # Recommend what addresses the problem the stakeholder named, not a fixed default.
            prob = str(f.get("business_problem", "")).lower()
            named = [o for o, hit in (("O2", re.search(r"idle|wait|between calls|pacing|dial", prob)),
                                       ("O1", re.search(r"wrap|notes?\b|after (the )?calls?|disposition|typing", prob))) if hit]
            chosen = "+".join(named) or ("O2+O1" if "call" in metric else "O1")
            parts = self._outcome_parts(str(f.get("target_metric", "")))
            reqs = [("summaries", "include", "Generate a call summary and suggested disposition within 10s of call end; agent can edit before saving"),
                    ("pacing", "include", f"Restore dialer pacing for {idle_team} to the documented default (see linked case)"),
                    ("consent", "include", "Only summarise calls where recording consent is captured")]
            target = f.get("target_value") or parts["target"]
            metrics = [{"metric": metric, "baseline": parts["baseline"] or "from agent_activity (per team, last 4 days)",
                        "target": target or "(target not given - open question)", "by": parts["when"]},
                       # Not stated by anyone: shown as a suggestion so it is not read as agreed.
                       {"metric": "wrap-up minutes per shift", "baseline": f"{wrap:.0%} of shift",
                        "target": "(suggested -30%; to agree with ops)"}]
            edge = ["regional languages / code-mixed calls", "calls without recording consent", "summary is wrong: agent edits, edits logged",
                    "very short calls (<20s)"]
            if not target:
                openq.append("What numeric target for the chosen metric counts as success?")
            st["assumptions"].append("Assumes wrap-up time is mostly note-taking (not confirmed with agents)")
        elif comp == "reports":
            chosen = "Extend existing CSV export"
            options = [{"id": "O1", "name": "Extend existing CSV export with filters", "impact": "self-serve", "effort": "S", "risk": "PII exposure", "deps": "reports module"},
                       {"id": "O2", "name": "Scheduled email of report", "impact": "no clicks", "effort": "M", "risk": "PII by email", "deps": "mailer"}]
            # Requirements come only from what stakeholders said, not from retrieved docs.
            text = st["original_text"].lower() + " " + " ".join(
                str(x["value"]) for x in st["facts"] if x["source"].startswith("user:") and not x.get("superseded_by")).lower()
            reqs = [("download", "include", "Users can download the payments report as CSV from the dashboard")]
            if "phone" in text:
                pol = "mask" if re.search(r"\bmask", text) else "include"
                reqs.append(("customer_phone", pol, "Export includes full customer phone numbers" if pol == "include" else "Export masks customer phone numbers"))
                openq.append("R-EXPORT-01 requires masking phone numbers unless the role is authorised - Compliance to confirm")
            metrics = [{"metric": "report requests to engineering per week", "baseline": "(unknown - open question)", "target": "0"}]
            edge = ["very large date ranges", "role without phone access", "timezone of dates in export (IST)"]
        else:
            options, chosen, reqs, metrics, edge, openq = self._generic_prd_body(case, f)
        for field, pol, text in reqs:
            self._ledger_add(case, comp or "general", field, text, pol, case["requester"], case["requester_role"], "proposed")
        learned = self._apply_learned_prd(case, options, edge)
        if isinstance(self.llm, ClaudeLLM) and learned < 2:
            self._prd_model_ideas(case, f, options, edge)
        elif learned >= 2:
            self.store.event(case["id"], "pm", "llm_prd_ideas_skipped", {"reason": f"{learned} learned item(s) apply"})
        nothing = [o for o in options if o["name"].startswith("Do nothing")] or [
            {"name": "Do nothing / process change only", "impact": "baseline to compare against; no build cost",
             "effort": "-", "risk": "problem persists", "deps": "-"}]
        options[:] = [o for o in options if not o["name"].startswith("Do nothing")] + nothing[:1]   # always last
        for i, o in enumerate(options):     # ids stay stable for the ones the recommendation names (before 'do nothing')
            o["id"] = f"O{i + 1}"
        openq[:] = [q for q in openq if not q.startswith("Product owner to choose")]
        if len(options) > 2:
            openq.append(f"Product owner to choose between {', '.join(o['id'] for o in options[:-1])} (recommendation above)")
        sections = self._prd_common(case, f, options, edge, openq, metrics)
        st["prd"] = {"title": st["original_text"][:80], "version": (st.get("prd") or {}).get("version", 0) + 1,
                     "problem": sections.pop("problem"), "users": sections.pop("users"),
                     "options": options, "chosen": chosen, "metrics": metrics, "edge_cases": edge,
                     "open_questions": openq, "goals": [g for g in [f.get("target_metric") or f.get("expected_outcome")] if g],
                     "non_goals": ["Production changes without review"],
                     "requirements": [{"id": f"R{i + 1}", "field": fl, "statement": tx, "policy": pol,
                                       "acceptance": self._acceptance(case, f, fl, tx)} for i, (fl, pol, tx) in enumerate(reqs)],
                     **sections}
        st["prd"]["path"] = self._write_prd_markdown(case)
        self.store.event(case["id"], "pm", "prd_drafted", {"version": st["prd"]["version"]})
        ready = st["prd"]["ready"]
        self._say(case, f"I've drafted PRD v{st['prd']['version']} (recommended approach: {chosen}). It covers the problem, "
                        f"affected users, {len(options)} option(s) including alternatives to what was asked, dependencies, "
                        f"requirements with acceptance criteria, success metrics, {len(edge)} edge case(s) and "
                        f"{len(openq)} open question(s). "
                        + ("It is ready for product owner approval." if ready else
                           "It is NOT implementation-ready yet: " + "; ".join(st["prd"]["blocking"]) + ".")
                        + " Product owner approval is needed before tickets are created.")

    # ---------------------------------------------------------------- product discovery helpers
    DATA_NEEDS = {"language": (r"language|hindi|marathi|regional", ["language", "lang"]),
                  "location": (r"gps|location", ["lat", "lon", "gps", "location"]),
                  "visit records": (r"\bvisit", ["visit"]),
                  "payment mandate": (r"autopay|mandate", ["mandate", "upi"]),
                  "agent": (r"leaderboard|rank|agent", ["agent"]),
                  "team": (r"\bteam", ["team"])}

    def _pm_ground(self, case):
        """Existing capabilities and dependencies, from the tools: docs, code, business rules, data."""
        st, text = case["state"], case["state"]["original_text"]
        t = lambda tool, **a: self._tool(case, "pm", tool, **a)  # noqa: E731
        low = text.lower()
        st["pm_dimensions"] = kb.product_dimensions(text)
        caps = [c for c in kb.CAPABILITIES if any(k in low for k in c["keywords"])]
        for c in caps:
            self._add_fact(case, f"existing_capability:{c['id']}", f"Existing capability: {c['title']}", "product docs")
        terms = [w for w in kb.search_terms(text, {}) if w not in kb.CODE_STOP]
        for r in (t("knowledge_search", query=" ".join(terms)) or {"results": []})["results"][:3]:
            if r["kind"] != "resolved_bug" and r["score"] >= 2:     # one shared word ("team") is not relevance
                self._add_fact(case, f"related:{r['id']}", f"{r['title']}: {r['body'][:160]}", f"knowledge:{r['id']}")
        mods = {}
        for term in terms[:4]:
            for h in (t("code_search", term=term) or {"hits": []})["hits"][:20]:
                if not h["file"].endswith("__init__.py"):
                    mods.setdefault(h["file"], set()).add(term)
        for fl, ts in sorted(mods.items()):
            self._add_fact(case, f"code_dependency:{fl}", f"{fl} (matches {', '.join(sorted(ts))})", "tool:code_search")
        comps = ({st["component"]} | {c["component"] for c in caps}) - {None}
        for comp in sorted(comps):
            for r in (t("read_rules", component=comp) or {"rules": []})["rules"]:
                self._add_fact(case, f"rule:{r['id']}", f"{r['id']}: {r['name']} (owner {r['owner_role']})", "tool:read_rules")
        self._pm_data_check(case, low)
        self.store.event(case["id"], "pm", "pm_grounded", {"dimensions": st["pm_dimensions"], "capabilities": [c["id"] for c in caps],
                                                           "modules": sorted(mods)})

    def _pm_data_check(self, case, low):
        """Does the data the request (or the stakeholder's answers) depends on exist?"""
        st = case["state"]
        t = lambda tool, **a: self._tool(case, "pm", tool, **a)  # noqa: E731
        done = set(st.setdefault("pm_data_checked", []))
        needs = [n for n, (rx, _) in self.DATA_NEEDS.items() if re.search(rx, low) and n not in done]
        st["pm_data_checked"] = sorted(done | set(needs))
        if needs:
            tables = [r["name"] for r in (t("query_db", sql="SELECT name FROM sqlite_master WHERE type='table'")
                                          or {"rows": []})["rows"] if re.fullmatch(r"[a-z_]+", r["name"])]
            cols = {}
            for tb in tables:
                rows = (t("query_db", sql=f"SELECT * FROM {tb} LIMIT 1") or {"rows": []})["rows"]
                if rows:
                    cols[tb] = list(rows[0])
            for n in needs:
                hits = [f"{tb}.{c}" for tb, cs in cols.items() for c in cs if any(w in c.lower() for w in self.DATA_NEEDS[n][1])]
                if hits:
                    self._add_fact(case, f"data_available:{n}", f"Data for {n}: {', '.join(hits[:4])}", "tool:query_db")
                else:
                    self._add_fact(case, f"data_gap:{n}", f"Data gap: no {n} field in any table ({', '.join(cols)})", "tool:query_db")

    @staticmethod
    def _outcome_parts(outcome: str) -> dict:
        o = outcome or ""
        ft = re.search(r"\bfrom\s+([^,;]+?)\s+to\s+([^,;]+?)(?=\s+(?:by|within|in|before)\b|[,;.]|$)", o, re.I)
        when = re.search(r"\b(by (?:end of )?\w+(?: \w+)?|within \d+ \w+|in \d+ \w+|q[1-4])\b", o, re.I)
        if ft:
            return {"baseline": ft.group(1).strip(), "target": ft.group(2).strip(), "when": when.group(0) if when else None}
        target = re.search(r"(\d+(?:\.\d+)?\s*%[^,.;]*|from [^,.;]+ to [^,.;]+|\d+\s*(?:x|times)|"
                           r"(?:under|below|less than|at least|over|above|within)\s+\d+\s*\w+|\bzero\s+\w+(?:\s\w+)?|\bno more\s+\w+)", o, re.I)
        when = re.search(r"\b(by (?:end of )?\w+(?: \w+)?|within \d+ \w+|in \d+ \w+|q[1-4])\b", o, re.I)
        return {"baseline": None, "target": target.group(0).strip() if target else None, "when": when.group(0) if when else None}

    def _generic_prd_body(self, case, f):
        st, text = case["state"], case["state"]["original_text"]
        dims = [kb.PRODUCT_DIMENSIONS[d] for d in st.get("pm_dimensions", [])]
        caps = [v for k, v in f.items() if k.startswith("existing_capability:")]
        gaps = [v for k, v in f.items() if k.startswith("data_gap:")]
        external = any(d in st.get("pm_dimensions", []) for d in ("payments", "field_mobile", "customer_messaging"))
        effort = "S-M" if caps else "L" if (gaps or external) else "M"
        options = [{"id": "O1", "name": f"As requested: {text.rstrip('.?!')}", "impact": f.get("expected_outcome") or "as described by the requester",
                    "effort": effort, "risk": "solves the stated symptom only if the problem is what we think" if not f.get("business_problem") else "-",
                    "deps": "; ".join(d for dm in dims for d in dm["deps"][:1]) or "-"}]
        if caps:
            options.append({"id": f"O{len(options) + 1}", "name": f"Extend the existing capability ({caps[0].replace('Existing capability: ', '')})",
                            "impact": "reuses what users already know", "effort": "S", "risk": "may not cover every need", "deps": "existing module"})
        for dm in dims:
            for name, why, eff in dm["alt"]:
                if all(o["name"] != name for o in options):
                    options.append({"id": f"O{len(options) + 1}", "name": name, "impact": why, "effort": eff,
                                    "risk": "smaller scope than asked", "deps": "-"})
        options.append({"id": f"O{len(options) + 1}", "name": "Do nothing / process change only",
                        "impact": "baseline to compare against; no build cost", "effort": "-", "risk": "problem persists", "deps": "-"})
        if gaps:
            missing = ", ".join(g.split("no ", 1)[-1].split(" field")[0] for g in gaps)
            chosen = f"Close the data gap first (no {missing} data), then pilot O1 with one team"
        elif caps:
            chosen = f"{options[1]['id']} (extend existing), pilot with one team"
        elif len(options) > 2 and options[1]["effort"] == "S":
            chosen = f"Pilot {options[1]['id']} ({options[1]['name']}) to test the need cheaply; build O1 if the metric moves"
        else:
            chosen = "O1 as an MVP with one team"
        reqs = [("core", "include", self._as_requirement(text, f.get("business_problem")))]
        for k, v in f.items():
            if k.startswith("rule:"):
                reqs.append((f"rule_{k[5:]}", "include", f"Must comply with {v}"))
        for g in gaps:
            reqs.append((f"data_{g.split(':')[0][:20]}", "include", g.replace("Data gap: no ", "Add a ").split(" field")[0] + " field and backfill it"))
        oc = self._outcome_parts(f.get("expected_outcome", ""))
        metrics = [{"metric": f.get("expected_outcome") or "(outcome not given)",
                    "baseline": oc["baseline"] or "unknown - measure for 2 weeks before launch",
                    "target": oc["target"] or "(target not given)", "by": oc["when"] or "(date not given)"}]
        edge = [e for dm in dims for e in dm["edge"]]
        openq = []
        for key, q in (("business_problem", "What problem does this solve, and what does it cost today?"),
                       ("affected_users", "Who exactly will use it and who else is affected?"),
                       ("expected_outcome", "Which metric should move, by how much and by when?")):
            if not f.get(key):
                openq.append(q)
        if f.get("expected_outcome") and not oc["target"]:
            openq.append("What numeric target counts as success?")
        openq += [f"{g} - where would this data come from?" for g in gaps]
        openq += [f"{v.split(':')[0]} applies - owner to confirm the design complies" for k, v in f.items() if k.startswith("rule:")]
        openq.append(f"Product owner to choose between {', '.join(o['id'] for o in options[:-1])} (recommendation above)")
        return options, chosen, reqs, metrics, edge, openq

    def _prd_common(self, case, f, options, edge, openq, metrics):
        st, text = case["state"], case["state"]["original_text"]
        dims = [kb.PRODUCT_DIMENSIONS[d] for d in st.get("pm_dimensions", [])]
        acts = [str(v) for k, v in f.items() if k.startswith("activity_")]
        problem = (f.get("business_problem") or f.get("report_need")
                   or (f"Leadership wants more productive agents ({f['target_metric']}). Activity data shows where time goes: "
                       + "; ".join(acts) if acts and f.get("target_metric") else None))
        users = (f.get("affected_users") or f.get("teams_in_scope")
                 or ("Collection agents and team leads" if st["component"] == "productivity" else None)
                 or (self._user_phrase(f.get("report_need")) if re.search(r"lead|manager|finance|ops|team", f.get("report_need", ""), re.I) else None))
        parties = sorted({p for dm in dims for p in dm["parties"]})
        caps = [v for k, v in f.items() if k.startswith(("existing_capability:", "existing_export", "related:"))]
        deps = ([v for k, v in f.items() if k.startswith(("code_dependency:", "data_available:", "data_gap:", "linked_open_case"))]
                + [d for dm in dims for d in dm["deps"]])
        rules = [v for k, v in f.items() if k.startswith("rule:")]
        challenge = (f"The request names a solution (\"{text}\"). " + (f"The underlying problem is: {problem.rstrip('.')}. " if problem else
                     "The underlying problem was not established; see open questions. ")
                     + f"{len(options) - 1} alternative(s) are compared below, including doing nothing.")
        blocking = []
        if not problem:
            blocking.append("the business problem is not established")
        if not any(m.get("target") and not str(m["target"]).startswith("(") for m in metrics):
            blocking.append("no measurable success target")
        if not users:
            blocking.append("affected users are not identified")
        for g in (v for k, v in f.items() if k.startswith("data_gap:")):
            blocking.append(f"{g.split(' (')[0].replace('Data gap: ', 'missing data: ')} - source not agreed")
        return {"problem": (f"{problem} (requested by {case['requester']}: \"{text}\")" if problem else
                            f"Requester ({case['requester']}) asks: {text}. Underlying problem not yet established."),
                "users": users or "(not identified - open question)", "affected_parties": parties,
                "challenge": challenge, "impact": f.get("expected_outcome") or f.get("target_metric") or "(not given)",
                "existing_capabilities": caps, "dependencies": list(dict.fromkeys(deps)), "constraints": rules,
                "rollout": "Pilot with one team for 2 weeks, compare the success metric with the baseline, then decide on full rollout.",
                "ready": not blocking, "blocking": blocking}

    def _acceptance(self, case, f, field, statement):
        users = self._user_phrase(f.get("affected_users"))
        oc = self._outcome_parts(f.get("expected_outcome", ""))
        if field == "core" and case["state"].get("pm_model_acceptance"):
            return case["state"]["pm_model_acceptance"] + ["Given a user without permission, when they try it, then access is refused and logged"]
        if field == "core":
            core = statement.split(", so that")[0].rstrip(".")
            out = [f"Given {users}, when they use it, then: {core[0].lower() + core[1:]}",
                   "Given a user without permission, when they try it, then access is refused and logged"]
            if oc["target"]:
                out.append(f"Success metric reaches {oc['target']}" + (f" (from {oc['baseline']})" if oc.get("baseline") else "")
                           + (f" {oc['when']}" if oc["when"] else "") + " in the pilot team")
            return out
        if field.startswith("rule_"):
            return [f"Given the rule is violated by an input, when the feature runs, then it is blocked (test per rule clause)"]
        if field.startswith("data_"):
            return ["Field exists, is populated for at least 95% of active records, and has an owner for updates"]
        return [f"{statement} - verified by a test"]

    @staticmethod
    def _as_requirement(text: str, problem: str | None) -> str:
        """'Can we get a mobile app for field agents?' -> 'Provide a mobile app for field agents'."""
        t = text.strip().rstrip("?.! ")
        t = re.sub(r"^(please\s+)?(can|could) (we|you) (get|have|add|build)\s+", "Provide ", t, flags=re.I)
        t = re.sub(r"^(we'?d|we would|i'?d|i would) (love|like)( to have)?\s+", "Provide ", t, flags=re.I)
        t = re.sub(r"^(we )?(need|want)( a feature)? to\s+", "", t, flags=re.I)
        t = re.sub(r"^(we )?(need|want)\s+(an? |the )?", "Provide a ", t, flags=re.I)
        t = re.sub(r"^(please\s+)?let\s+", "Let ", t, flags=re.I)
        t = re.sub(r"^it would be (great|nice) to have\s+", "Provide ", t, flags=re.I)
        t = t[0].upper() + t[1:]
        return t + (f", so that this no longer happens: {problem.rstrip('.')}" if problem else "") + "."

    @staticmethod
    def _user_phrase(users: str | None) -> str:
        m = re.search(r"\b(?:\d+\s+)?(?:[a-z]+\s){0,2}?(?:field agents|agents|team leads|ops leads|leads|managers|customers|"
                      r"finance|compliance|operations|staff)\b", (users or "").lower())
        return (m.group(0).strip() if m else "an intended user")

    # ------------------------------------------------------------------ learning (offline gets better)
    def _case_concepts(self, st) -> set:
        f = self._facts_of(st)
        return kb.concepts(" ".join([st["original_text"], str(f.get("symptom", "")), str(f.get("business_problem", ""))]))

    def _learn_from_merge(self, case, user):
        """A model-written fix that an engineer merged becomes a learned fix offline mode can reuse."""
        st, cid = case["state"], case["id"]
        green = next((a for a in reversed(st["fix"]["attempts"]) if a.get("outcome") == "green"), None)
        cause = st.get("confirmed_cause") or {}
        if not green or not green.get("edits") or cause.get("playbook") or green["hypothesis"].startswith("Learned from"):
            return                       # playbook fixes are already known; a reused fix is already stored
        repro = st.get("repro_test")
        if not repro:
            p = self.settings.workspaces / cid / f"tests/test_repro_{cause.get('id')}.py"
            repro = p.read_text(encoding="utf-8") if p.exists() else None
        if not repro:
            return
        meta = {"component": st["component"], "file": green["edits"][0]["path"], "edits": green["edits"],
                "repro_test": repro, "terms": sorted(self._case_concepts(st)), "hypothesis": cause.get("label", ""),
                "source_case": cid, "approved_by": user, "signed_off_by": st.get("signed_off_by")}
        self.store.exec("INSERT OR REPLACE INTO knowledge(id,kind,title,body,component,source,owner,version,verified_at,meta) "
                        "VALUES (?,?,?,?,?,?,?,1,?,?)",
                        (f"LF-{cid}", "learned_fix", f"Learned fix: {meta['hypothesis'][:80]}", st["original_text"],
                         st["component"], f"merged PR {st['pr'].get('pr')}", user, now(), json.dumps(meta)))
        self.store.event(cid, "supervisor", "learned_fix_saved", {"id": f"LF-{cid}", "file": meta["file"]})

    def _learned_fix(self, case, path):
        st = case["state"]
        mine = self._case_concepts(st)
        best, score = None, 0.0
        for r in self.store.all("SELECT id, meta FROM knowledge WHERE kind='learned_fix'"):
            m = json.loads(r["meta"])
            if m["file"] != path:
                continue
            other = set(m["terms"])
            j = len(mine & other) / len(mine | other) if mine | other else 0
            if j > score:
                best, score = dict(m, id=r["id"], similarity=round(j, 2)), j
        return best if score >= 0.25 else None

    def _reproduce_learned(self, case, lf) -> bool:
        """Free, offline: the learned test must FAIL on the current code, i.e. the same defect is present."""
        st, cid = case["state"], case["id"]
        rp = "tests/test_repro_observed_defect.py"
        workspace_prepare(self.settings, cid)
        self.gw.call(case, "fixer", "workspace_write", {"case_id": cid, "edits": [{"path": rp, "create": lf["repro_test"]}]})
        r = self.gw.call(case, "fixer", "run_tests", {"case_id": cid, "select": [rp]})
        out = r["data"] if r["ok"] else {"failed": [], "output": ""}
        st.setdefault("repro_attempts", [])
        if not (out["failed"] and "AssertionError" in out["output"] and "ERROR " not in out["output"]):
            st["repro_attempts"].append(f"learned fix {lf['id']} does not apply: its test passes on the current code")
            self.store.event(cid, "investigator", "learned_fix_not_applicable", {"id": lf["id"]})
            return False
        st["repro_attempts"].append(f"reproduced with the test of learned fix {lf['id']} (similarity {lf['similarity']})")
        st["causes"] = [c for c in st["causes"] if c["id"] != "observed_defect"] + [
            {"id": "observed_defect", "label": lf["hypothesis"][:200], "implies": "bug", "resolution": "fix",
             "playbook": None, "runbook": None, "score": 0}]
        self._add_tags(case, [
            {"target": "observed_defect", "kind": "cause", "dir": 1, "strength": "strong",
             "text": f"Reproduced: the test from {lf['source_case']} (fix approved by {lf['approved_by']}) fails on the current code",
             "source": "run_tests"},
            {"target": "observed_defect", "kind": "cause", "dir": 1, "strength": "weak",
             "text": f"Report matches {lf['source_case']} (similarity {lf['similarity']})", "source": "learned"}])
        st.update(repro_test=lf["repro_test"], reproduced=True, learned_fix=lf)
        self.store.event(cid, "investigator", "reproduced_from_learned_fix", {"id": lf["id"], "similarity": lf["similarity"]})
        return True

    def _learn_from_prd(self, case, approver):
        st, prd = case["state"], case["state"]["prd"]
        opts = [{k: o[k] for k in ("name", "impact", "effort", "risk")} for o in prd["options"] if o.get("source") == "model"]
        edges = st.get("pm_model_edges", [])
        if not opts and not edges:
            return
        meta = {"dimensions": st.get("pm_dimensions", []), "terms": sorted(self._case_concepts(st)),
                "options": opts, "edge_cases": edges, "source_case": case["id"], "approved_by": approver}
        self.store.exec("INSERT OR REPLACE INTO knowledge(id,kind,title,body,component,source,owner,version,verified_at,meta) "
                        "VALUES (?,?,?,?,?,?,?,1,?,?)",
                        (f"LP-{case['id']}", "learned_prd", f"Approved PRD ideas: {st['original_text'][:70]}", st["original_text"],
                         st["component"], f"PRD v{prd['version']} approved", approver, now(), json.dumps(meta)))
        self.store.event(case["id"], "pm", "learned_prd_saved", {"options": len(opts), "edge_cases": len(edges)})

    def _apply_learned_prd(self, case, options, edge) -> int:
        st = case["state"]
        dims, mine, n = set(st.get("pm_dimensions", [])), self._case_concepts(st), 0
        for r in self.store.all("SELECT id, meta FROM knowledge WHERE kind='learned_prd'"):
            m = json.loads(r["meta"])
            if m["source_case"] == case["id"]:
                continue
            other = set(m["terms"])
            j = len(mine & other) / len(mine | other) if mine | other else 0
            if not (dims & set(m["dimensions"]) and j >= 0.2):
                continue
            for o in m["options"]:
                if all(o["name"].lower() != x["name"].lower() for x in options):
                    options.append(dict(o, id=f"O{len(options) + 1}", deps=f"learned from {m['source_case']}", source="learned"))
                    n += 1
            for e in m["edge_cases"]:
                if e not in edge:
                    edge.append(e); n += 1
        return n

    def _prd_model_ideas(self, case, f, options, edge):
        """LLM modes: alternatives and edge cases beyond the catalogue, each tied to a gathered fact."""
        st = case["state"]
        keys = {k: str(v)[:200] for k, v in f.items() if not k.startswith(("_", "evidence:"))}
        brief = {"request": st["original_text"], "existing_options": [o["name"] for o in options], "existing_edge_cases": edge}
        try:
            ideas = self.llm.prd_ideas(case["id"], brief, keys)
        except Exception as e:
            self.store.event(case["id"], "pm", "llm_prd_ideas_failed", {"error": str(e)[:200]})
            return
        ok_basis = set(keys) | {"request", "business_problem"}
        kept, dropped = 0, []
        for a in (ideas.get("alternatives") or [])[:3]:
            if a.get("basis") in ok_basis and all(a["name"].lower() != o["name"].lower() for o in options):
                options.insert(len(options), {"id": f"O{len(options) + 1}", "name": a["name"][:90], "impact": a["impact"][:120],
                                              "effort": a["effort"], "risk": a["risk"][:100], "deps": f"basis: {a['basis']}",
                                              "source": "model"})
                kept += 1
            else:
                dropped.append(a.get("name"))
        for e in (ideas.get("edge_cases") or [])[:4]:
            if e.get("basis") in ok_basis and e["text"] not in edge:
                edge.append(e["text"][:160]); kept += 1
                st.setdefault("pm_model_edges", []).append(e["text"][:160])
            else:
                dropped.append(e.get("text"))
        ac = [x[:200] for x in (ideas.get("acceptance") or []) if re.match(r"\s*given\b", x, re.I) and re.search(r"\bthen\b", x, re.I)]
        if ac:
            st["pm_model_acceptance"] = ac[:3]
        self.store.event(case["id"], "pm", "llm_prd_ideas", {"kept": kept, "dropped_ungrounded": dropped})

    def _write_prd_markdown(self, case) -> str:
        st, p = case["state"], case["state"]["prd"]
        L = [f"# PRD v{p['version']}: {p['title']}", "", f"Case {case['id']} - requested by {case['requester']}", "",
             "## 1. Problem", p["problem"], "", "## 2. Users and affected parties", f"- Users: {p['users']}"]
        L += [f"- Affected: {x}" for x in p.get("affected_parties", [])]
        L += ["", "## 3. Proposed solution, challenged", p.get("challenge", ""), "",
              "## 4. Business impact and success metrics", f"Expected outcome: {p.get('impact')}", "",
              "| Metric | Baseline | Target | By |", "|---|---|---|---|"]
        L += [f"| {m['metric']} | {m['baseline']} | {m['target']} | {m.get('by', '')} |" for m in p["metrics"]]
        L += ["", "## 5. Existing capabilities"] + ([f"- {x}" for x in p.get("existing_capabilities", [])] or ["- none found"])
        L += ["", "## 6. Dependencies and constraints"] + [f"- {x}" for x in p.get("dependencies", []) + p.get("constraints", [])]
        L += ["", "## 7. Options considered", "| Id | Option | Impact | Effort | Risk |", "|---|---|---|---|---|"]
        L += [f"| {o['id']} | {o['name']} | {o['impact']} | {o['effort']} | {o['risk']} |" for o in p["options"]]
        L += ["", f"**Recommendation:** {p['chosen']}", "", "## 8. Requirements and acceptance criteria"]
        for r in p.get("requirements", []):
            L += [f"- **{r['id']}** {r['statement']}"] + [f"  - [ ] {a}" for a in r["acceptance"]]
        L += ["", "## 9. Edge cases"] + [f"- {x}" for x in p["edge_cases"]]
        L += ["", "## 10. Open questions"] + [f"- {x}" for x in p["open_questions"]]
        L += ["", "## 11. Non-goals"] + [f"- {x}" for x in p["non_goals"]]
        L += ["", "## 12. Rollout", p.get("rollout", ""), "", "## Readiness",
              "Implementation-ready." if p["ready"] else "Not ready: " + "; ".join(p["blocking"])]
        path = self.settings.artifacts / f"PRD-{case['id']}.md"
        self.settings.artifacts.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(L), encoding="utf-8")
        return str(path)

    def _stage_ticketing(self, case):
        st = case["state"]
        if st.get("tickets_created"):
            return
        for e in self.ledger(case["id"]):
            if e["status"] == "agreed" and e["field"] != "_solution":
                self.gw.call(case, "pm", "create_ticket", {"title": e["statement"][:70], "body": e["statement"], "req_ids": [e["id"]]})
        st["tickets_created"] = True
        self._say(case, "PRD approved. Engineering tickets created and linked to requirement IDs; I'll track them and update you.")

    def _create_ticket(self, case, title, body, req_ids):
        tid = new_id("ENG")
        self.store.exec("INSERT INTO tickets VALUES (?,?,?,?,?,?,?)", (tid, case["id"], title, body, "open", json.dumps(req_ids or []), now()))
        self._add_commitment(case, "delivery", f"ticket {tid}", "engineer", 72)
        return {"ticket": tid}

    def ticket_status(self, tid: str, status: str, user: str):
        t = self.store.one("SELECT * FROM tickets WHERE id=?", (tid,))
        if not t:
            raise PlatformError("no such ticket")
        self.store.exec("UPDATE tickets SET status=? WHERE id=?", (status, tid))
        case = self._case(t["case_id"])
        self.store.event(case["id"], user, "ticket_status", {"ticket": tid, "status": status})
        if status == "done":
            self._close_commitments(case, f"ticket {tid}")
        if case["stage"] == "follow_up":
            case["status"] = "open"
            case["state"]["pending"] = None
            self._run(case)

    # ====================================================== decision ledger
    def ledger(self, cid: str) -> list[dict]:
        return self.store.all("SELECT * FROM ledger WHERE case_id=? ORDER BY ts", (cid,))

    def _ledger_add(self, case, feature, field, statement, polarity, source, role, status, supersedes=None) -> str:
        n = self.store.one("SELECT COUNT(*) n FROM ledger")["n"] + 1
        eid = f"D-{n}"
        self.store.exec("INSERT INTO ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (eid, case["id"], feature, field, statement, polarity, source, role, status, supersedes, None, None, now()))
        self.store.event(case["id"], source, "ledger_entry", {"id": eid, "statement": statement, "status": status})
        return eid

    def _ledger_status(self, eid, status, reason, superseded_by=None):
        row = self.store.one("SELECT case_id, status FROM ledger WHERE id=?", (eid,))
        self.store.exec("UPDATE ledger SET status=?, reason=?, superseded_by=COALESCE(?, superseded_by) WHERE id=?",
                        (status, reason, superseded_by, eid))
        self.store.event(row["case_id"], "ledger", "ledger_status", {"id": eid, "from": row["status"], "to": status, "reason": reason})

    def add_requirement(self, cid: str, user: str, statement: str, field: str | None = None, polarity: str | None = None) -> dict:
        """A stakeholder states a requirement. Conflicts freeze; nothing is overwritten."""
        case = self._case(cid)
        u = self.user(user)
        s = statement.lower()
        field = field or ("customer_phone" if "phone" in s else "general")
        polarity = polarity or ("mask" if re.search(r"\b(mask|hide|must not)", s) else "include")
        feature = case["state"]["component"] or "general"
        if not self.settings.ledger:   # ablation: free-text PRD, last writer wins
            for e in self.ledger(cid):
                if e["field"] == field and e["status"] in ("agreed", "proposed"):
                    self._ledger_status(e["id"], "superseded", "overwritten (ledger disabled)")
            eid = self._ledger_add(case, feature, field, statement, polarity, user, u["role"], "agreed")
            return {"entry": eid, "conflict": False}
        conflicts = [e for e in self.ledger(cid) if e["feature"] == feature and e["field"] == field
                     and e["status"] in ("agreed", "proposed") and e["polarity"] != polarity]
        eid = self._ledger_add(case, feature, field, statement, polarity, user, u["role"], "proposed")
        if not conflicts:
            return {"entry": eid, "conflict": False}
        for e in conflicts:
            self._ledger_status(e["id"], "disputed", f"conflicts with {eid} from {user}")
        held = []
        for t in self.store.all("SELECT * FROM tickets WHERE case_id=?", (cid,)):
            if set(json.loads(t["req_ids"])) & {e["id"] for e in conflicts}:
                self.store.exec("UPDATE tickets SET status='on_hold' WHERE id=?", (t["id"],))
                held.append(t["id"])
        regulatory = field == "customer_phone"
        roles = [["product_owner", "admin"]] + ([["compliance", "admin"]] if regulatory else [])
        aid = new_id("APR")
        old = conflicts[0]
        payload = {"summary": f"Conflict on {feature}.{field}", "positions": [
            {"entry": old["id"], "who": old["source"], "role": old["source_role"], "said": old["statement"], "when": old["ts"]},
            {"entry": eid, "who": user, "role": u["role"], "said": statement, "when": now()}],
            "options": ["Mask by default; full numbers only for an authorised role, with access logged",
                        f"Keep {old['id']} as agreed", f"Adopt {eid}"], "held_tickets": held}
        self.store.exec("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, cid, "conflict", json.dumps(roles), json.dumps(payload), "pending", None, None,
                         (case["state"].get("prd") or {}).get("version", 1), now(), None))
        for p in payload["positions"]:
            self.store.notify(cid, "conflict", f"Conflicting requirements on {feature}.{field}: " +
                              " vs ".join(f"{x['who']}: '{x['said']}'" for x in payload["positions"]), to_user=p["who"])
        self.store.event(cid, "pm", "conflict_detected", payload)
        case["state"]["flags"]["conflict"] = aid
        self.store.save_case(case)
        return {"entry": eid, "conflict": True, "disputed": [e["id"] for e in conflicts], "approval": aid, "held_tickets": held}

    def resolve_conflict(self, approval_id: str, user: str, decision: str, statement: str | None = None, reason: str = "") -> dict:
        """decision: 'keep_old' | 'adopt_new' | 'compromise'. Needs every required role to sign."""
        row = self.store.one("SELECT * FROM approvals WHERE id=? AND kind='conflict'", (approval_id,))
        if not row or row["status"] != "pending":
            raise PlatformError("conflict approval not pending")
        u = self.user(user)
        sets = json.loads(row["required_roles"])
        payload = json.loads(row["payload"])
        signed = payload.setdefault("signed", [])
        match = next((i for i, rs in enumerate(sets) if u["role"] in rs and i not in [s["set"] for s in signed]), None)
        if match is None:
            raise PlatformError(f"role '{u['role']}' cannot resolve this conflict")
        if payload.get("decision") and payload["decision"] != decision:
            raise PlatformError(f"decision differs from the one already signed ({payload['decision']})")
        payload["decision"] = decision
        payload["statement"] = statement or payload.get("statement")
        signed.append({"set": match, "user": user, "role": u["role"]})
        done = len(signed) == len(sets)
        self.store.exec("UPDATE approvals SET payload=?, status=?, decided_by=?, reason=?, decided_at=? WHERE id=?",
                        (json.dumps(payload), "approved" if done else "pending", user, reason, now(), approval_id))
        if not done:
            return {"status": "pending"}
        case = self._case(row["case_id"])
        old_id, new_eid = payload["positions"][0]["entry"], payload["positions"][1]["entry"]
        old = self.store.one("SELECT * FROM ledger WHERE id=?", (old_id,))
        if decision == "keep_old":
            self._ledger_status(old_id, "agreed", f"conflict resolved by {user}: {reason}")
            self._ledger_status(new_eid, "rejected", reason)
            winner = old_id
        else:
            text = payload.get("statement") or self.store.one("SELECT statement FROM ledger WHERE id=?", (new_eid,))["statement"]
            pol = "mask"
            winner = self._ledger_add(case, old["feature"], old["field"], text, pol, user, u["role"], "agreed", supersedes=old_id)
            self._ledger_status(old_id, "superseded", f"superseded by {winner}: {reason}", superseded_by=winner)
            if new_eid != winner:
                self._ledger_status(new_eid, "superseded" if decision == "compromise" else "agreed", f"folded into {winner}", superseded_by=winner if decision == "compromise" else None)
        if case["state"].get("prd"):
            case["state"]["prd"]["version"] += 1
            for appr in case["state"]["prd"].get("approvers", []):
                self.store.notify(case["id"], "prd_changed", f"PRD changed to v{case['state']['prd']['version']}: {decision} on {old['field']}", to_user=appr)
        for t in self.store.all("SELECT * FROM tickets WHERE case_id=? AND status='on_hold'", (case["id"],)):
            self.store.exec("UPDATE tickets SET status='open', body=body || ? WHERE id=?", (f"\n[updated: follows {winner}]", t["id"]))
        case["state"]["flags"].pop("conflict", None)
        self.store.event(case["id"], user, "conflict_resolved", {"decision": decision, "winner": winner})
        self.store.save_case(case)
        return {"status": "resolved", "winner": winner}

    # ================================================== stage: follow-up
    def _stage_follow_up(self, case):
        st = case["state"]
        f = st["flags"]
        if f.get("verification") in ("passed", "failed"):
            if f["verification"] == "failed":
                self._reopen(case)
            return
        cause = st.get("confirmed_cause") or {}
        res = cause.get("resolution")
        if case["relation"] == "duplicate":
            return
        if res == "fix":
            if not f.get("merged"):
                self._wait(case, {"kind": "merge"})
                return
            facts = self._facts_of(st)
            date = facts.get("date") or (datetime.fromisoformat(self.settings.today) - timedelta(days=1)).date().isoformat()
            t = lambda tool, **a: self._tool(case, "follow_up", tool, **a)  # noqa: E731
            api = t("call_sandbox_api", endpoint="dashboard.daily_total", date=date)
            rows = t("query_db", sql="SELECT ts, amount, reversed, reversed_amount FROM payments")
            ok = False
            if api is not None and rows is not None:
                src = sum(r["amount"] - (r["reversed_amount"] if r["reversed"] else 0) for r in rows["rows"] if kb.ist_date(r["ts"]) == date)
                ok = abs(api["value"] - src) < 1
                self.store.event(case["id"], "follow_up", "auto_verification", {"date": date, "dashboard": api["value"], "source": src, "ok": ok})
            if not ok:
                f["verification"] = "failed"
                self._reopen(case)
                return
            self._wait(case, {"kind": "confirmation"},
                       f"The fix is released. The dashboard total for {date} now matches the source data ({api['value']:,.0f}). "
                       f"Your original report was: \"{st['original_text']}\" Can you confirm it now matches your {facts.get('expected_source', 'expected figure')}?")
        elif res == "config_change":
            if not f.get("staging_applied"):
                apr = self.store.one("SELECT id FROM approvals WHERE case_id=? AND kind='config_change->follow_up' AND status='approved'", (case["id"],))
                d = st["config_diff"]
                r = self.gw.call(case, "investigator", "apply_config_staging", {"key": d["key"], "value": d["proposed"]},
                                 approval_id=apr["id"] if apr else None)
                f["staging_applied"] = r["ok"]
                if not r["ok"]:
                    self._wait(case, {"kind": "blocked"}, f"Could not apply in staging: {r.get('error')}")
                    return
                self.store.notify(case["id"], "action_needed", f"Approved change verified in staging; please apply in production: {d['action']}", to_role=d["owner_role"])
                self._add_commitment(case, "delivery", "production change", d["owner_role"], 24)
            if not f.get("prod_applied"):
                self._wait(case, {"kind": "prod_change"}, "The approved change works in staging. The owner now applies it in production (the AI never changes production); I'll verify afterwards.")
                return
            self._wait(case, {"kind": "confirmation"}, f"The change ({st['config_diff']['action']}) is live. Your original report: \"{st['original_text']}\" - is it resolved?")
        elif res == "explain":
            self._wait(case, {"kind": "confirmation"}, "Does this answer your request? If you still need a change (e.g. later calling for customers who ask for it), say so and I'll open an enhancement request with Compliance as approver.")
        else:  # PRD / tickets
            open_t = self.store.all("SELECT id FROM tickets WHERE case_id=? AND status != 'done'", (case["id"],))
            if open_t:
                self._wait(case, {"kind": "delivery", "tickets": [t["id"] for t in open_t]})
                return
            self._wait(case, {"kind": "confirmation"}, f"All tickets for your request are delivered. Original request: \"{st['original_text']}\" - does the delivered solution address it?")

    def _reopen(self, case):
        st = case["state"]
        st["flags"] = {"reinvestigate": True}
        st["confirmed_cause"] = None
        st["fix"] = {"attempts": []}
        st["budgets"]["tool_calls"] = 0
        st["reopen_count"] = st.get("reopen_count", 0) + 1
        self.gw.invalidate(case["id"])
        ws = self.settings.workspaces / case["id"]
        if ws.exists():   # keep the old branch for the audit trail, start a fresh one
            ws.rename(ws.with_name(f"{case['id']}-attempt{st['reopen_count']}"))
        case["stage"] = "investigate"
        case["status"] = "open"
        self.store.event(case["id"], "follow_up", "case_reopened", {"count": st["reopen_count"]})
        self._say(case, "The result did not hold up, so I've reopened the investigation with the new evidence.")

    def _on_closed(self, case):
        st = case["state"]
        cause = st.get("confirmed_cause") or {}
        self._close_commitments(case, "")
        if cause:
            self.store.exec("INSERT OR REPLACE INTO knowledge(id,kind,title,body,component,source,owner,version,verified_at) VALUES (?,?,?,?,?,?,?,1,?)",
                            (f"KB-{case['id']}", "resolved_case", cause["label"], f"Root cause {cause['id']}; resolution {cause['resolution']}. "
                             + "; ".join(a.get("hypothesis", "") + "->" + a.get("outcome", "") for a in st["fix"]["attempts"]),
                             st["component"], case["id"], "platform", now()))
        self.store.event(case["id"], "supervisor", "case_closed", {"cause": cause.get("id"), "note": st.get("resolution_note")})
        self._say(case, "Closing this case. Thanks for confirming." if st["flags"].get("verification") == "passed" else "Case closed.")

    # =================================================== stage: escalated
    def _stage_escalated(self, case):
        st = case["state"]
        if st["flags"].get("human_extended"):
            return      # an engineer extended the budget: go back to investigate, do not re-escalate
        if st.get("escalation_report"):
            if not st["flags"].get("human_extended"):
                self._wait(case, {"kind": "takeover"})
            return
        shares, causes = clf.score(st, self.policy.classification.get("weights", {}))
        calls = self.store.all("SELECT tool, args, outcome, summary FROM tool_calls WHERE case_id=? ORDER BY seq", (case["id"],))
        deploy = next((f["value"] for f in st["facts"] if f["key"] == "recent_deploy"), None)
        told = [f for f in st["facts"] if f["source"].startswith("user:") and not f.get("superseded_by")]
        lines = [f"# Escalation report - {case['id']}", "", f"Requester: {case['requester']}  Severity: {case['severity']}",
                 "", "## What the requester reported", f"> {st.get('original_text', '')}"]
        lines += [f"- {f['key']}: {f['value']}" for f in told] or ["- (no further details given)"]
        lines += [f"- asked: {a['question']} -> {a.get('answer') or '(no answer)'}" for a in st["asked"]]
        lines += ["", "## Bug statement", json.dumps(st.get("bug_statement"), indent=2), "", "## Hypotheses (ranked)"]
        for c in causes:
            ev = [t for t in st["tags"] if t["target"] == c["id"]]
            lines.append(f"- {c['label']} (score {c['score']})")
            lines += [f"    {'+' if t['dir'] > 0 else '-'} {t['text']} [{t['source']}]" for t in ev]
        lines += ["", "## Fix attempts"] + [f"- {a.get('n')}. {a.get('hypothesis')}: {a.get('outcome')} failed={a.get('failed_tests')}" for a in st["fix"]["attempts"]]
        lines += ["", "## Tool queries"] + [f"- {c['tool']} {c['args']} -> {c['outcome']}" for c in calls]
        if st.get("investigation_notes"):
            lines += ["", "## Investigation findings"] + [f"- {o[:300]}" for o in st["investigation_notes"]]
        if st.get("repro_attempts"):
            lines += ["", "## Reproduction attempts"] + [f"- {a}" for a in st["repro_attempts"]]
        lines += ["", "## Unavailable evidence / assumptions"] + [f"- {a}" for a in st["assumptions"]]
        lines += ["", "## Suggested next checks", "- Review the failing tests above against the hypotheses",
                  "- Check production-only data that the sandbox cannot reproduce",
                  "", f"## Suggested owner\nengineer owning {st['component']} (last change: {deploy or 'n/a'})"]
        path = self.settings.artifacts / f"ESC-{case['id']}.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        st["escalation_report"] = str(path)
        self.store.notify(case["id"], "escalation", f"Case {case['id']} escalated with full investigation: {path.name}", to_role="engineer")
        self._add_commitment(case, "delivery", "engineer takeover", "engineer", 4)
        self.store.event(case["id"], "supervisor", "escalated", {"report": str(path)})
        # Say what is actually being handed over (not "hypotheses, attempts" when there were none).
        if not kb.EVALUATORS.get(st["component"] or "") and not st.get("investigation_notes"):
            why = "I don't have an investigation playbook for this part of the system"
        elif not kb.EVALUATORS.get(st["component"] or "") and not st.get("repro_attempts") and not st["fix"]["attempts"]:
            why = "I don't have a playbook for this part of the system and could not reproduce it offline"
        elif st["fix"]["attempts"]:
            why = f"my {len(st['fix']['attempts'])} fix attempt(s) did not pass the tests"
        elif st.get("repro_attempts"):
            why = "I investigated but could not reproduce it with a failing test"
        else:
            why = "the evidence did not point to a single cause"
        handed = [self._fact_phrase(f["key"], f["value"]) for f in told if f["key"] in self.SUMMARY_KEYS]
        parts = (["what you told me (" + "; ".join(handed) + ")"] if handed else ["your report"])
        if st.get("investigation_notes"):
            parts.append(f"what I found in the code, logs and data ({len(st['investigation_notes'])} findings)")
        if any(c["score"] for c in causes):
            parts.append("the ranked hypotheses and evidence")
        if st["fix"]["attempts"]:
            parts.append("the fix attempts and failing tests")
        self._wait(case, {"kind": "takeover"}, f"I couldn't resolve this myself: {why}. I've handed it to an engineer with "
                                               + ", ".join(parts) + ". I'll keep you updated.")

    def extend_budget(self, cid: str, user: str) -> dict:
        u = self.user(user)
        if u["role"] not in ("engineer", "admin"):
            raise PlatformError("only engineers can extend the budget")
        case = self._case(cid)
        case["state"]["flags"]["human_extended"] = True
        case["state"]["flags"]["reinvestigate"] = True
        case["state"]["budgets"]["tool_calls"] = 0
        case["state"]["fix"] = {"attempts": []}
        case["state"]["escalation_report"] = None
        case["state"]["pending"] = None
        case["status"] = "open"
        self.store.event(cid, user, "budget_extended", {})
        self.store.save_case(case)
        self._run(case)
        return {"ok": True}

    # ===================================================== human override
    def override(self, cid: str, user: str, new_type: str, reason: str) -> dict:
        u = self.user(user)
        if u["role"] not in ("engineer", "product_owner", "admin", "team_lead"):
            raise PlatformError("role cannot override classification")
        if new_type not in clf.TYPES:
            raise PlatformError(f"type must be one of {clf.TYPES}")
        case = self._case(cid)
        st = case["state"]
        ai = case["top_type"]
        self.store.exec("INSERT INTO feedback VALUES (?,?,?,?,?,?,?,?)",
                        (new_id("FB"), cid, "classification", ai, new_type, reason,
                         json.dumps({"shares": st["type_shares"], "facts": self._facts_of(st)}, default=str), now()))
        self._add_tags(case, [{"target": new_type, "kind": "type", "dir": 1, "strength": "strong", "text": f"Human override by {user}: {reason}", "source": f"human:{user}"},
                              {"target": new_type, "kind": "type", "dir": 1, "strength": "strong", "text": f"Human override (weight 2) by {user}", "source": f"human:{user}"}])
        st["committed"] = True
        st["pending"] = None
        st["confirmed_cause"] = None if new_type in ("feature", "enhancement") else st["confirmed_cause"]
        self._rescore(case, f"human override by {user}: {reason}", actor=user)
        case["stage"] = "classify"
        case["status"] = "open"
        self.store.event(cid, user, "classification_overridden", {"from": ai, "to": new_type, "reason": reason})
        self.store.save_case(case)
        self._run(case)
        return {"from": ai, "to": case["top_type"]}

    # ============================================================= views
    def prd_view(self, cid: str) -> dict:
        case = self._case(cid)
        prd = case["state"].get("prd") or {}
        entries = self.ledger(cid)
        return {"prd": prd, "requirements": [e for e in entries if e["status"] in ("agreed", "proposed", "disputed")],
                "history": entries, "conflict_banner": any(e["status"] == "disputed" for e in entries)}

    def metrics(self) -> dict:
        q = self.store.one
        cases = self.store.list_cases()
        return {
            "cases": len(cases),
            "by_stage": {s: sum(1 for c in cases if c["stage"] == s) for s in {c["stage"] for c in cases}},
            "tool_calls": q("SELECT COUNT(*) n FROM tool_calls")["n"],
            "gateway_denials": q("SELECT COUNT(*) n FROM tool_calls WHERE outcome='denied'")["n"],
            "tool_errors": q("SELECT COUNT(*) n FROM tool_calls WHERE outcome='error'")["n"],
            "overrides": q("SELECT COUNT(*) n FROM feedback WHERE decision_type='classification'")["n"],
            "reopens": q("SELECT COUNT(*) n FROM events WHERE kind='case_reopened'")["n"],
            "escalations": q("SELECT COUNT(*) n FROM events WHERE kind='escalated'")["n"],
            "llm_cost_usd": round(q("SELECT COALESCE(SUM(cost_usd),0) c FROM llm_calls")["c"], 4),
            "llm_calls": q("SELECT COUNT(*) n FROM llm_calls")["n"],
            "llm_mode": getattr(self.llm, "name", "offline"),
        }

    def inject_failure(self, tool: str, mode: str | None):
        if tool == "fixer":
            self.fixer_mode = mode
        elif mode:
            self.gw.injected[tool] = mode
        else:
            self.gw.injected.pop(tool, None)
