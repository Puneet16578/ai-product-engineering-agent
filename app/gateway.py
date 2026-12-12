"""Tool gateway: the single choke point for every agent action.

Checks, in order: tool exists -> agent is allowed that tool -> risk class rule
-> human-side access (role of the requester the agent acts for) -> argument
guards (patch allowlist, hidden tests) -> failure injection -> execute with
retry/backoff -> mask sensitive fields -> log (including denials).
"""
from __future__ import annotations

import json
import posixpath
import re
import time

from .db import Store, now
from .tools import TOOL_FUNCS, ToolError

PHONE = re.compile(r"\b\d{10}\b")


class Denied(Exception):
    pass


class ToolGateway:
    def __init__(self, store: Store, settings, rbac: dict):
        self.store = store
        self.settings = settings
        self.rbac = rbac
        self.extra: dict = {}           # internal tools registered by the platform
        self.injected: dict = {}        # tool -> "error" | "timeout" (failure injection for demos/evals)
        self._cache: dict = {}          # idempotency / loop detection, per case

    def invalidate(self, cid: str | None):
        """Drop cached reads for a case (after a release or config change the world changed)."""
        for k in [k for k in self._cache if k[0] == cid]:
            del self._cache[k]

    def register(self, name: str, fn):
        self.extra[name] = fn

    # ------------------------------------------------------------------
    def call(self, case: dict | None, agent: str, tool: str, args: dict | None = None,
             approval_id: str | None = None) -> dict:
        args = dict(args or {})
        cid = case["id"] if case else None
        spec = self.rbac["tools"].get(tool)
        t0 = time.perf_counter()
        try:
            if spec is None:
                raise Denied(f"unknown tool '{tool}'")
            risk = spec["risk"]
            if tool not in self.rbac["agents"].get(agent, []):
                raise Denied(f"agent '{agent}' is not permitted to use '{tool}'")
            if risk == "R5":
                raise Denied("R5 production change: never executed by the AI; a human must perform it")
            if risk == "R4" and not self._approved(approval_id, cid):
                raise Denied("R4 action requires an approved approval record")
            if risk == "R2" and agent != "fixer":
                raise Denied("R2 sandbox writes are reserved for the fixer agent")
            if tool == "workspace_write":
                self._check_patch(args.get("edits", []))
            if tool == "query_db" and case and "payments" in args.get("sql", "").lower():
                pass  # row-level team scoping would go here; sandbox data is single-tenant
            key = (cid, tool, json.dumps(args, sort_keys=True, default=str))
            if risk in ("R0", "R1") and key in self._cache:
                result = dict(self._cache[key], _cached=True)
                self._log(cid, agent, tool, risk, args, True, "cached", result, t0)
                return {"ok": True, "data": result, "cached": True}
            result = self._execute(tool, args, case)
            if risk == "R1":
                result = self._mask(result, case)
                self._cache[key] = result
            self._log(cid, agent, tool, risk, args, True, "ok", result, t0)
            return {"ok": True, "data": result}
        except Denied as e:
            self._log(cid, agent, tool, spec["risk"] if spec else "?", args, False, "denied", {"error": str(e)}, t0)
            self.store.event(cid, "gateway", "tool_denied", {"agent": agent, "tool": tool, "reason": str(e)})
            return {"ok": False, "denied": True, "error": str(e)}
        except Exception as e:  # tool failure after retries
            self._log(cid, agent, tool, spec["risk"] if spec else "?", args, True, "error", {"error": str(e)}, t0)
            self.store.event(cid, "gateway", "tool_failed", {"agent": agent, "tool": tool, "error": str(e)})
            return {"ok": False, "error": str(e), "unavailable": True}

    # ------------------------------------------------------------------
    def _execute(self, tool, args, case, retries: int = 2):
        delay = 0.05
        for attempt in range(retries + 1):
            try:
                mode = self.injected.get(tool)
                if mode == "error":
                    raise ToolError(f"injected failure: {tool} unavailable")
                if mode == "timeout":
                    raise TimeoutError(f"injected timeout: {tool}")
                if tool in self.extra:
                    return self.extra[tool](case=case, **args)
                return TOOL_FUNCS[tool](self.settings, **args)
            except (ToolError, TimeoutError, OSError):
                if attempt == retries:
                    raise
                time.sleep(delay)
                delay *= 2

    def _check_patch(self, edits):
        allow = self.rbac.get("patch_allowlist", [])
        block = self.rbac.get("patch_blocklist", [])
        for e in edits:
            raw = e["path"].replace("\\", "/")
            p = posixpath.normpath(raw)
            # "collections_app/../tests/x" passed the prefix check before; normalise and refuse escapes.
            if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or p == ".." or p.startswith("../") or p != raw.lstrip("./"):
                raise Denied(f"patch path '{raw}' is not a plain path inside the workspace")
            if any(b in p for b in block):
                # New repro tests may be CREATED under tests/repro_*; existing tests can't be edited.
                if not (re.fullmatch(r"tests/test_repro_[\w-]+\.py", p) and "create" in e):
                    raise Denied(f"patch touches protected path '{p}' (tests/CI/hidden tests need engineer approval)")
                continue
            if not any(p.startswith(a) for a in allow):
                raise Denied(f"patch path '{p}' is outside the allowlist {allow}")
            text = e.get("new", "") + e.get("create", "")
            if re.search(r"pytest\.mark\.(skip|xfail)", text):
                raise Denied("adding skip/xfail markers is not allowed")

    def _approved(self, approval_id, cid) -> bool:
        if not approval_id:
            return False
        row = self.store.one("SELECT status, case_id FROM approvals WHERE id=?", (approval_id,))
        return bool(row and row["status"] == "approved" and row["case_id"] == cid)

    def _mask(self, result, case):
        role = (case or {}).get("requester_role")
        if role in self.rbac.get("masking", {}).get("unmasked_roles", []):
            return result
        s = json.dumps(result, default=str)
        s = PHONE.sub(lambda m: m.group(0)[:2] + "******" + m.group(0)[-2:], s)
        return json.loads(s)

    def _log(self, cid, agent, tool, risk, args, allowed, outcome, result, t0):
        summary = json.dumps(result, default=str)[:600]
        self.store.exec("INSERT INTO tool_calls(case_id,agent,tool,risk,args,allowed,outcome,summary,latency_ms,ts) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (cid, agent, tool, risk, json.dumps(args, default=str)[:600], int(allowed), outcome,
                         summary, round((time.perf_counter() - t0) * 1000, 2), now()))
