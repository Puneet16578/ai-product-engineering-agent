"""HTTP API + web UI. Identity is the X-User header (demo users in policy/rbac.yaml)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, field_validator

from .platform import Platform, PlatformError

app = FastAPI(title="Autonomous AI Product & Engineering Agent")
_lock = threading.RLock()
_platform: Platform | None = None
STATIC = Path(__file__).parent / "static"


def P() -> Platform:
    global _platform
    if _platform is None:
        _platform = Platform()
    return _platform


def _status(e: PlatformError) -> int:
    msg = str(e)
    if msg.startswith("unknown user"):
        return 401
    return 403 if "role" in msg or "only" in msg else 400


def _do(fn, *a, **k):
    with _lock:
        try:
            return fn(*a, **k)
        except PlatformError as e:
            raise HTTPException(_status(e), str(e))


@app.exception_handler(PlatformError)
def _platform_error(request: Request, e: PlatformError):
    # Endpoints that call the platform outside _do (e.g. P().user in /api/approvals) used to
    # turn an unknown X-User into a 500.
    return JSONResponse({"detail": str(e)}, status_code=_status(e))


def _not_blank(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("must not be blank")
    return v


class Text(BaseModel):
    text: str
    _nb = field_validator("text")(_not_blank)


class Override(BaseModel):
    type: str
    reason: str
    _nb = field_validator("reason")(_not_blank)


class Decision(BaseModel):
    approve: bool
    reason: str = ""


class Requirement(BaseModel):
    statement: str
    _nb = field_validator("statement")(_not_blank)
    field: str | None = None
    polarity: str | None = None


class Conflict(BaseModel):
    decision: str
    statement: str | None = None
    reason: str = ""


class Status(BaseModel):
    status: str


class Tick(BaseModel):
    advance_hours: float = 0


class Inject(BaseModel):
    tool: str
    mode: str | None = None


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
def health():
    p = P()
    return {"ok": True, "llm_mode": getattr(p.llm, "name", "offline"), "policy_stages": len(p.policy.stages)}


@app.get("/api/users")
def users():
    return P().rbac["users"]


@app.get("/api/cases")
def cases():
    return P().store.list_cases()


@app.post("/api/cases")
def create(body: Text, x_user: str = Header(...)):
    cid = _do(P().create_case, x_user, body.text)
    return case(cid)


@app.get("/api/cases/{cid}")
def case(cid: str):
    p = P()
    c = p.store.get_case(cid)
    if not c:
        raise HTTPException(404, "no such case")
    approvals = p.store.all("SELECT * FROM approvals WHERE case_id=? ORDER BY ts", (cid,))
    for a in approvals:
        a["payload"] = json.loads(a["payload"])
        a["required_roles"] = json.loads(a["required_roles"])
    return {"case": c, "messages": p.store.messages(cid), "events": p.store.events(cid),
            "ledger": p.ledger(cid), "prd": p.prd_view(cid), "approvals": approvals,
            "tickets": p.store.all("SELECT * FROM tickets WHERE case_id=?", (cid,)),
            "tool_calls": p.store.all("SELECT * FROM tool_calls WHERE case_id=? ORDER BY seq", (cid,)),
            "commitments": p.store.all("SELECT * FROM commitments WHERE case_id=?", (cid,))}


@app.post("/api/cases/{cid}/messages")
def message(cid: str, body: Text, x_user: str = Header(...)):
    _do(P().post_message, cid, x_user, body.text)
    return case(cid)


@app.post("/api/cases/{cid}/override")
def override(cid: str, body: Override, x_user: str = Header(...)):
    _do(P().override, cid, x_user, body.type, body.reason)
    return case(cid)


@app.post("/api/cases/{cid}/signoff")
def signoff(cid: str, x_user: str = Header(...)):
    _do(P().signoff_pr, cid, x_user)
    return case(cid)


@app.post("/api/cases/{cid}/merge")
def merge(cid: str, x_user: str = Header(...)):
    _do(P().merge_pr, cid, x_user)
    return case(cid)


@app.post("/api/cases/{cid}/config-applied")
def config_applied(cid: str, x_user: str = Header(...)):
    _do(P().config_applied, cid, x_user)
    return case(cid)


@app.post("/api/cases/{cid}/extend-budget")
def extend(cid: str, x_user: str = Header(...)):
    _do(P().extend_budget, cid, x_user)
    return case(cid)


@app.post("/api/cases/{cid}/requirements")
def requirement(cid: str, body: Requirement, x_user: str = Header(...)):
    return _do(P().add_requirement, cid, x_user, body.statement, body.field, body.polarity)


@app.post("/api/cases/{cid}/resume")
def resume(cid: str):
    _do(P().resume, cid)
    return case(cid)


@app.get("/api/approvals")
def approvals(x_user: str = Header(...)):
    p = P()
    role = p.user(x_user)["role"]
    out = []
    for a in p.store.all("SELECT * FROM approvals WHERE status='pending' ORDER BY ts"):
        roles = json.loads(a["required_roles"])
        signed = [s["set"] for s in json.loads(a["payload"]).get("signed", [])]
        if any(role in rs for i, rs in enumerate(roles) if i not in signed):
            a["payload"] = json.loads(a["payload"])
            a["required_roles"] = roles
            out.append(a)
    return out


@app.post("/api/approvals/{aid}")
def decide(aid: str, body: Decision, x_user: str = Header(...)):
    return _do(P().decide_approval, aid, x_user, body.approve, body.reason)


@app.post("/api/conflicts/{aid}")
def conflict(aid: str, body: Conflict, x_user: str = Header(...)):
    return _do(P().resolve_conflict, aid, x_user, body.decision, body.statement, body.reason)


@app.post("/api/tickets/{tid}")
def ticket(tid: str, body: Status, x_user: str = Header(...)):
    _do(P().ticket_status, tid, body.status, x_user)
    return {"ok": True}


@app.post("/api/followups/tick")
def tick(body: Tick):
    return _do(P().tick, body.advance_hours)


@app.get("/api/metrics")
def metrics():
    return P().metrics()


@app.get("/api/outbox")
def outbox():
    return P().store.all("SELECT * FROM outbox ORDER BY seq DESC LIMIT 100")


@app.post("/api/admin/inject")
def inject(body: Inject, x_user: str = Header(...)):
    if P().user(x_user)["role"] != "admin":
        raise HTTPException(403, "admin only")
    P().inject_failure(body.tool, body.mode)
    return {"injected": P().gw.injected, "fixer_mode": P().fixer_mode}


@app.post("/api/admin/reset")
def reset(x_user: str = Header(...)):
    global _platform
    if P().user(x_user)["role"] != "admin":
        raise HTTPException(403, "admin only")
    with _lock:
        _platform.store.con.close()
        _platform = Platform(fresh=True)
    return {"reset": True}
