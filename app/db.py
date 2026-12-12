"""Persistent store (SQLite; schema is Postgres-portable).

Source of truth for case state, the append-only event log, the decision
ledger, approvals, commitments, feedback and traces. The events table is
protected by triggers: UPDATE and DELETE are rejected at the database level,
so the audit trail cannot be rewritten by application code either.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, title TEXT, requester TEXT, requester_role TEXT, team TEXT,
  stage TEXT, status TEXT, severity TEXT, top_type TEXT, relation TEXT, parent_id TEXT,
  state TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, ts TEXT, actor TEXT, kind TEXT, payload TEXT);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TABLE IF NOT EXISTS messages(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, ts TEXT, sender TEXT, role TEXT, text TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  id TEXT PRIMARY KEY, case_id TEXT, feature TEXT, field TEXT, statement TEXT, polarity TEXT,
  source TEXT, source_role TEXT, status TEXT, supersedes TEXT, superseded_by TEXT, reason TEXT, ts TEXT);
CREATE TRIGGER IF NOT EXISTS ledger_statement_immutable BEFORE UPDATE OF statement, source, feature, field ON ledger
  BEGIN SELECT RAISE(ABORT, 'ledger entries are immutable; add a superseding entry'); END;
CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, case_id TEXT, kind TEXT, required_roles TEXT, payload TEXT, status TEXT,
  decided_by TEXT, reason TEXT, version INTEGER, ts TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS commitments(
  id TEXT PRIMARY KEY, case_id TEXT, kind TEXT, awaiting TEXT, from_role TEXT, due_at TEXT,
  status TEXT, on_overdue TEXT, reminders INTEGER DEFAULT 0, ts TEXT);
CREATE TABLE IF NOT EXISTS tickets(
  id TEXT PRIMARY KEY, case_id TEXT, title TEXT, body TEXT, status TEXT, req_ids TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS tool_calls(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, agent TEXT, tool TEXT, risk TEXT, args TEXT,
  allowed INTEGER, outcome TEXT, summary TEXT, latency_ms REAL, ts TEXT);
CREATE TABLE IF NOT EXISTS llm_calls(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, purpose TEXT, model TEXT, input_tokens INTEGER,
  output_tokens INTEGER, cost_usd REAL, latency_ms REAL, ok INTEGER, error TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS feedback(
  id TEXT PRIMARY KEY, case_id TEXT, decision_type TEXT, ai_value TEXT, human_value TEXT, reason TEXT,
  snapshot TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS knowledge(
  id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, component TEXT, source TEXT, owner TEXT,
  version INTEGER, verified_at TEXT, valid_until TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, to_user TEXT, to_role TEXT, kind TEXT, text TEXT, ts TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.con = sqlite3.connect(self.path, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.con.commit()

    # ---- generic helpers -------------------------------------------------
    def exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.con.execute(sql, args)
            self.con.commit()
            return cur

    def all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.all(sql, args)
        return rows[0] if rows else None

    # ---- cases ------------------------------------------------------------
    def create_case(self, title, requester, role, team, state, stage="intake") -> str:
        cid = new_id("CASE")
        t = now()
        self.exec("INSERT INTO cases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (cid, title, requester, role, team, stage, "open", "P3", None, "new", None,
                   json.dumps(state), t, t))
        return cid

    def get_case(self, cid: str) -> dict | None:
        row = self.one("SELECT * FROM cases WHERE id=?", (cid,))
        if row:
            row["state"] = json.loads(row["state"])
        return row

    def save_case(self, case: dict) -> None:
        """Checkpoint: called after every graph step."""
        self.exec("UPDATE cases SET stage=?, status=?, severity=?, top_type=?, relation=?, parent_id=?, "
                  "state=?, title=?, updated_at=? WHERE id=?",
                  (case["stage"], case["status"], case["severity"], case["top_type"], case["relation"],
                   case["parent_id"], json.dumps(case["state"]), case["title"], now(), case["id"]))

    def list_cases(self) -> list[dict]:
        return self.all("SELECT id,title,requester,team,stage,status,severity,top_type,relation,parent_id,"
                        "created_at,updated_at FROM cases ORDER BY created_at DESC")

    # ---- events / messages ----------------------------------------------
    def event(self, cid: str | None, actor: str, kind: str, payload: dict | None = None) -> None:
        self.exec("INSERT INTO events(case_id,ts,actor,kind,payload) VALUES (?,?,?,?,?)",
                  (cid, now(), actor, kind, json.dumps(payload or {}, default=str)))

    def events(self, cid: str) -> list[dict]:
        rows = self.all("SELECT * FROM events WHERE case_id=? ORDER BY seq", (cid,))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    def message(self, cid: str, sender: str, role: str, text: str, meta: dict | None = None) -> None:
        self.exec("INSERT INTO messages(case_id,ts,sender,role,text,meta) VALUES (?,?,?,?,?,?)",
                  (cid, now(), sender, role, text, json.dumps(meta or {})))

    def messages(self, cid: str) -> list[dict]:
        rows = self.all("SELECT * FROM messages WHERE case_id=? ORDER BY seq", (cid,))
        for r in rows:
            r["meta"] = json.loads(r["meta"] or "{}")
        return rows

    def notify(self, cid: str, kind: str, text: str, to_user: str | None = None, to_role: str | None = None):
        self.exec("INSERT INTO outbox(case_id,to_user,to_role,kind,text,ts) VALUES (?,?,?,?,?,?)",
                  (cid, to_user, to_role, kind, text, now()))
