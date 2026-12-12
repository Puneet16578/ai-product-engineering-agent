"""Build the sandbox environment: SQLite DB (payments, config, rules, deploys,
job runs, agent activity) and structured JSON logs.

`overrides` lets eval cases create variants of the world (e.g. a failed sync
job, a team-specific calling window) without touching the defaults.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

TODAY = "2026-12-12"

PAYMENTS = [
    # 11 Dec IST, early morning (stored on 10 Dec UTC): total 38,000
    ("2026-12-10T19:15:00Z", 12000, 0, 0, "ag1", "team_a", "9876500001"),
    ("2026-12-10T20:40:00Z", 9500, 0, 0, "ag2", "team_a", "9876500002"),
    ("2026-12-10T23:10:00Z", 16500, 0, 0, "ag5", "team_b", "9876500003"),
    # 11 Dec IST, daytime
    ("2026-12-11T05:00:00Z", 25000, 0, 0, "ag1", "team_a", "9876500004"),
    ("2026-12-11T07:30:00Z", 31000, 0, 0, "ag3", "team_a", "9876500005"),
    ("2026-12-11T10:00:00Z", 18000, 0, 0, "ag6", "team_b", "9876500006"),
    ("2026-12-11T08:00:00Z", 4000, 1, 1500, "ag2", "team_a", "9876500007"),  # partial refund
    # 10 Dec IST daytime
    ("2026-12-10T07:00:00Z", 22000, 0, 0, "ag4", "team_a", "9876500008"),
    # 9 Dec IST daytime, includes a FULL reversal and a partial refund
    ("2026-12-09T06:00:00Z", 20000, 0, 0, "ag1", "team_a", "9876500009"),
    ("2026-12-09T09:00:00Z", 15000, 1, 15000, "ag5", "team_b", "9876500010"),
    ("2026-12-09T11:00:00Z", 8000, 1, 3000, "ag6", "team_b", "9876500011"),
]

CONFIG = [
    ("business_timezone", "Asia/Kolkata", "global", "engineer", 0),
    ("calling_window_start", "08:00", "global", "compliance", 1),
    ("calling_window_end", "19:00", "global", "compliance", 1),
    ("whatsapp_api_key_expires_at", "2026-12-01", "global", "engineer", 0),
    ("whatsapp_template_status", "approved", "global", "engineer", 0),
    ("dialer_pacing_ratio", "2.5", "global", "engineer", 0),
    ("dialer_pacing_ratio.team_b", "1.0", "team_b", "team_lead", 0),
]

RULES = [
    ("R-CALL-01", "Recovery calls only between 08:00 and 19:00 local time", "dialer", "all",
     "08:00", "19:00", "regulation: RBI Fair Practices Code for recovery agents", "compliance", "2023-01-01"),
    ("R-EXPORT-01", "Customer phone numbers in exports must be masked unless role is authorised",
     "reports", "all", "", "", "internal policy: data protection", "compliance", "2025-04-01"),
]

DEPLOYS = [
    ("D-101", "2026-11-20T09:00:00Z", "dialer", "collections_app/dialer.py", "Read team-specific calling windows"),
    ("D-102", "2026-12-02T11:00:00Z", "notifier", "collections_app/notifier.py", "Retry on provider 5xx"),
    ("D-103", "2026-12-09T10:00:00Z", "dashboard", "collections_app/dashboard.py",
     "Refactor daily aggregation to use stored timestamp date"),
]

JOB_RUNS = [(f"payments_sync", f"2026-12-{d:02d}T21:00:00Z", "success") for d in range(8, 12)]

AGENTS = [("ag1", "team_a"), ("ag2", "team_a"), ("ag3", "team_a"), ("ag4", "team_a"),
          ("ag5", "team_b"), ("ag6", "team_b"), ("ag7", "team_b"), ("ag8", "team_b")]


def _activity():
    rows = []
    for d in range(8, 12):
        for i, (ag, team) in enumerate(AGENTS):
            if team == "team_a":
                calls, talk, idle, wrap, ptp = 62 + i, 210, 55, 150, 9 + i % 3
            else:
                calls, talk, idle, wrap, ptp = 38 + i % 3, 170, 140, 135, 6 + i % 2
            rows.append((ag, team, f"2026-12-{d:02d}", calls, talk, idle, wrap, 480, ptp))
    return rows


def _logs(config: dict):
    logs = []
    # Dialer: rejected attempts after 19:00 IST on 11 Dec (13:35Z = 19:05 IST)
    end = config.get("calling_window_end.team_a") or config.get("calling_window_end", "19:00")
    eh, em = map(int, end.split(":"))
    base = eh * 60 + em - 330          # IST -> UTC minutes
    for i, off in enumerate([5, 12, 20, 28, 35]):
        m = base + off
        hh, mm = m // 60, m % 60
        logs.append({"ts": f"2026-12-11T{hh:02d}:{mm:02d}:00Z", "service": "dialer", "level": "WARN",
                     "event": "call_rejected", "reason": "OUTSIDE_CALLING_WINDOW", "team": "team_a",
                     "agent_id": f"ag{1 + i % 4}", "window_end": end})
    for i in range(6):
        logs.append({"ts": f"2026-12-11T0{4 + i}:00:00Z", "service": "dialer", "level": "INFO",
                     "event": "call_placed", "team": "team_a" if i % 2 else "team_b"})
    # Notifier failures (provider auth)
    if config.get("whatsapp_api_key_expires_at", "9999") < TODAY:
        for i in range(8):
            logs.append({"ts": f"2026-12-1{1 if i < 4 else 2}T0{3 + i % 4}:1{i}:00Z", "service": "notifier",
                         "level": "ERROR", "event": "whatsapp_send_failed", "status": 401,
                         "error": "AUTH_KEY_EXPIRED"})
    # Dashboard requests are healthy (wrong numbers, not errors)
    for d in ("2026-12-11", "2026-12-12"):
        logs.append({"ts": f"{d}T04:00:00Z", "service": "dashboard", "level": "INFO",
                     "event": "daily_total_served", "status": 200})
    return sorted(logs, key=lambda r: r["ts"])


def build(db_path: Path, logs_path: Path, overrides: dict | None = None) -> None:
    overrides = overrides or {}
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    c = con.cursor()
    c.executescript("""
    CREATE TABLE payments(id INTEGER PRIMARY KEY, ts TEXT, amount REAL, reversed INT, reversed_amount REAL,
                          agent_id TEXT, team TEXT, customer_phone TEXT);
    CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT, scope TEXT, owner_role TEXT, regulatory INT,
                        updated_at TEXT);
    CREATE TABLE business_rules(id TEXT PRIMARY KEY, name TEXT, component TEXT, scope TEXT, value_start TEXT,
                        value_end TEXT, source TEXT, owner_role TEXT, effective_from TEXT);
    CREATE TABLE deploys(id TEXT PRIMARY KEY, ts TEXT, service TEXT, files TEXT, summary TEXT);
    CREATE TABLE job_runs(id INTEGER PRIMARY KEY, job TEXT, ts TEXT, status TEXT);
    CREATE TABLE agent_activity(agent_id TEXT, team TEXT, date TEXT, calls INT, talk_min INT, idle_min INT,
                        wrap_min INT, shift_min INT, ptp_count INT);
    """)
    c.executemany("INSERT INTO payments(ts,amount,reversed,reversed_amount,agent_id,team,customer_phone) "
                  "VALUES (?,?,?,?,?,?,?)", PAYMENTS)
    config = {k: v for k, v, *_ in CONFIG}
    rows = [list(r) for r in CONFIG]
    for k, v in overrides.get("config", {}).items():
        config[k] = v
        found = [r for r in rows if r[0] == k]
        if found:
            found[0][1] = v
        else:
            scope = k.split(".", 1)[1] if "." in k else "global"
            rows.append([k, v, scope, "team_lead", 0])
    c.executemany("INSERT INTO config VALUES (?,?,?,?,?,'2026-11-01')", rows)
    rules = [list(r) for r in RULES]
    for r in overrides.get("rules", []):
        rules.append(r)
    c.executemany("INSERT INTO business_rules VALUES (?,?,?,?,?,?,?,?,?)", rules)
    c.executemany("INSERT INTO deploys VALUES (?,?,?,?,?)", DEPLOYS)
    jobs = list(JOB_RUNS)
    if overrides.get("sync_failed"):
        jobs[-1] = ("payments_sync", "2026-12-11T21:00:00Z", "failed")
    c.executemany("INSERT INTO job_runs(job,ts,status) VALUES (?,?,?)", jobs)
    c.executemany("INSERT INTO agent_activity VALUES (?,?,?,?,?,?,?,?,?)", _activity())
    con.commit()
    con.close()
    with open(logs_path, "w", encoding="utf-8") as f:
        for line in _logs(config):
            f.write(json.dumps(line) + "\n")


if __name__ == "__main__":
    here = Path(__file__).resolve().parent.parent / "runtime"
    build(here / "sandbox.db", here / "logs.jsonl")
    print("sandbox built in", here)
