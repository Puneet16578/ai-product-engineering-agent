"""Authorised integrations with the sandbox environment.

Agents never import this module directly; every call goes through
app.gateway.ToolGateway, which applies RBAC, risk class, masking, retries
and logging.
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from .config import SANDBOX_SRC, Settings


class ToolError(Exception):
    pass


def _load_module(settings: Settings, name: str):
    path = settings.deployed / "collections_app" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"deployed_{name}_{uuid.uuid4().hex[:6]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ro(settings: Settings) -> sqlite3.Connection:
    uri = f"file:{settings.sandbox_db.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _config(settings: Settings) -> dict:
    with _ro(settings) as con:
        return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM config")}


# ------------------------------------------------------------ R1: read ----
def search_logs(settings, service=None, event=None, contains=None, since=None, until=None, limit=50):
    out = []
    with open(settings.logs, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if service and r.get("service") != service:
                continue
            if event and r.get("event") != event:
                continue
            if contains and contains.lower() not in line.lower():
                continue
            if since and r["ts"] < since:
                continue
            if until and r["ts"] > until:
                continue
            out.append(r)
    return {"count": len(out), "lines": out[:limit]}


SQL_ALLOWED = re.compile(r"^\s*(select|with)\b", re.I)
SQL_FORBIDDEN = re.compile(r"\b(insert|update|delete|drop|alter|create|attach|pragma|replace)\b", re.I)


def query_db(settings, sql: str, params: list | None = None, limit: int = 200):
    if not SQL_ALLOWED.match(sql) or SQL_FORBIDDEN.search(sql) or ";" in sql.strip().rstrip(";"):
        raise ToolError("query guard: only single SELECT statements are allowed")
    with _ro(settings) as con:
        con.set_progress_handler(None, 0)
        rows = [dict(r) for r in con.execute(sql, params or []).fetchmany(limit)]
    return {"rows": rows, "row_count": len(rows)}


def read_config(settings, prefix: str | None = None):
    with _ro(settings) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM config")]
    if prefix:
        rows = [r for r in rows if r["key"].startswith(prefix)]
    return {"config": rows}


def read_rules(settings, component: str | None = None):
    with _ro(settings) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM business_rules")]
    if component:
        rows = [r for r in rows if r["component"] == component]
    return {"rules": rows}


def deploy_history(settings, service: str | None = None):
    with _ro(settings) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM deploys ORDER BY ts DESC")]
    if service:
        rows = [r for r in rows if r["service"] == service]
    return {"deploys": rows}


def job_runs(settings, job: str = "payments_sync"):
    with _ro(settings) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM job_runs WHERE job=? ORDER BY ts DESC", (job,))]
    return {"runs": rows}


def code_search(settings, term: str, root: str | None = None):
    base = Path(root) if root else settings.deployed
    hits = []
    for f in sorted((base / "collections_app").glob("*.py")):
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if term.lower() in line.lower():
                hits.append({"file": f"collections_app/{f.name}", "line": i, "text": line.strip()})
    return {"hits": hits[:40]}


def read_source(settings, file: str):
    p = settings.deployed / file
    if "hidden_tests" in file or not p.resolve().is_relative_to(settings.deployed.resolve()):
        raise ToolError("path not allowed")
    return {"file": file, "source": p.read_text(encoding="utf-8")}


def call_sandbox_api(settings, endpoint: str, **params):
    if endpoint == "dashboard.daily_total":
        mod = _load_module(settings, "dashboard")
        with _ro(settings) as con:
            pays = [dict(r) for r in con.execute("SELECT ts, amount, reversed, reversed_amount FROM payments")]
        return {"endpoint": endpoint, "date": params["date"], "value": mod.daily_total(pays, params["date"])}
    if endpoint == "dialer.can_call":
        mod = _load_module(settings, "dialer")
        ok, reason = mod.can_call(params["time"], _config(settings), params.get("team"))
        return {"endpoint": endpoint, "allowed": ok, "reason": reason, **params}
    if endpoint == "dialer.pacing":
        mod = _load_module(settings, "dialer")
        return {"endpoint": endpoint, "team": params["team"], "ratio": mod.pacing_ratio(_config(settings), params["team"])}
    if endpoint == "notifier.send":
        mod = _load_module(settings, "notifier")
        return {"endpoint": endpoint, **mod.send_template(_config(settings), settings.today, "payment_reminder", "9999999999")}
    raise ToolError(f"unknown endpoint {endpoint}")


def agent_activity(settings, team: str | None = None):
    sql = ("SELECT team, COUNT(DISTINCT agent_id) agents, ROUND(AVG(calls),1) calls_per_day, "
           "ROUND(AVG(talk_min),1) talk_min, ROUND(AVG(idle_min),1) idle_min, ROUND(AVG(wrap_min),1) wrap_min, "
           "ROUND(AVG(shift_min),1) shift_min, ROUND(AVG(ptp_count),1) ptp_per_day FROM agent_activity "
           + ("WHERE team=? " if team else "") + "GROUP BY team")
    with _ro(settings) as con:
        rows = [dict(r) for r in con.execute(sql, (team,) if team else ())]
    return {"activity": rows}


# ------------------------------------------------ R2: sandbox workspace ----
def workspace_prepare(settings, case_id: str) -> Path:
    ws = settings.workspaces / case_id
    if ws.exists():
        return ws
    ws.mkdir(parents=True)
    shutil.copytree(settings.deployed / "collections_app", ws / "collections_app")
    shutil.copytree(SANDBOX_SRC / "tests", ws / "tests")
    reg = settings.deployed / "regression_tests"          # repro tests of earlier merged fixes
    if reg.exists():
        for f in reg.glob("test_*.py"):
            shutil.copy2(f, ws / "tests" / f.name)
    _git(ws, "init", "-q")
    _git(ws, "add", "-A")
    _git(ws, "-c", "user.email=agent@sandbox", "-c", "user.name=ai-agent", "commit", "-q", "-m", "base")
    _git(ws, "checkout", "-q", "-b", f"fix/{case_id.lower()}")
    return ws


def _git(ws: Path, *args):
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, timeout=60)


def workspace_write(settings, case_id: str, edits: list[dict]):
    """edits: [{"path": str, "old": str, "new": str} | {"path": str, "create": str}]"""
    ws = workspace_prepare(settings, case_id)
    for e in edits:
        p = ws / e["path"]
        if "create" in e:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(e["create"], encoding="utf-8")
            continue
        src = p.read_text(encoding="utf-8")
        if src.count(e["old"]) != 1:
            raise ToolError(f"edit target not found exactly once in {e['path']}")
        p.write_text(src.replace(e["old"], e["new"]), encoding="utf-8")
    return {"workspace": str(ws), "edited": [e["path"] for e in edits]}


def workspace_reset_file(settings, case_id: str, path: str):
    ws = workspace_prepare(settings, case_id)
    _git(ws, "checkout", "-q", "--", path)
    return {"reset": path}


def run_tests(settings, case_id: str, select: list[str] | None = None, extra_dir: str | None = None):
    """Run pytest in the workspace in a subprocess with a time limit.

    The runner itself reports results; the agent's claims are never used as proof.
    """
    ws = workspace_prepare(settings, case_id)
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=line", "-rA"]
    args += select or ["tests"]
    try:
        proc = subprocess.run(args, cwd=ws, capture_output=True, text=True, timeout=settings.test_timeout)
    except subprocess.TimeoutExpired:
        return {"passed": [], "failed": ["<timeout>"], "green": False, "output": "timeout"}
    out = proc.stdout + proc.stderr
    passed = re.findall(r"^PASSED (\S+)", out, re.M)
    failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", out, re.M)
    # Exit code 0 alone is not "green": a pytest.ini with --collect-only, or a selection that matches
    # nothing, also exits 0. Green requires that tests actually ran and passed.
    return {"passed": passed, "failed": failed, "green": proc.returncode == 0 and bool(passed) and not failed,
            "returncode": proc.returncode,
            "output": out[-3000:]}


def workspace_diff(settings, case_id: str) -> str:
    ws = workspace_prepare(settings, case_id)
    _git(ws, "add", "-A")
    return _git(ws, "diff", "--cached", "HEAD").stdout


def open_pr(settings, case_id: str, title: str, body: str):
    ws = workspace_prepare(settings, case_id)
    _git(ws, "add", "-A")
    _git(ws, "-c", "user.email=agent@sandbox", "-c", "user.name=ai-agent", "commit", "-q", "-m", title)
    diff = _git(ws, "diff", "HEAD~1", "HEAD").stdout
    settings.artifacts.mkdir(parents=True, exist_ok=True)
    pr_path = settings.artifacts / f"PR-{case_id}.md"
    pr_path.write_text(f"# {title}\n\nBranch: `fix/{case_id.lower()}` (workspace `{ws}`)\n\n{body}\n\n"
                       f"## Diff\n```diff\n{diff}\n```\n", encoding="utf-8")
    return {"pr": f"PR-{case_id}", "path": str(pr_path), "branch": f"fix/{case_id.lower()}", "diff": diff}


def merge_pr_to_deployed(settings, case_id: str):
    """HUMAN action (engineer role): release the reviewed branch to the deployed copy."""
    ws = settings.workspaces / case_id
    base = _git(ws, "rev-list", "--max-parents=0", "HEAD").stdout.split()[0]
    changed = [n for n in _git(ws, "diff", "--name-only", base, "HEAD").stdout.split()
               if n.endswith(".py") and "__pycache__" not in n]
    norm = lambda s: s.replace("\r\n", "\n")  # noqa: E731
    # Only files this branch changed are released, and only if nobody released a change to them
    # since the branch was cut (copying every file used to revert other merged fixes silently).
    conflicts = [n for n in changed if n.startswith("collections_app/") and (settings.deployed / n).exists()
                 and norm((settings.deployed / n).read_text(encoding="utf-8")) != norm(_git(ws, "show", f"{base}:{n}").stdout)]
    if conflicts:
        raise ToolError(f"{', '.join(conflicts)} changed in the deployed code after this branch was cut; "
                        "the PR must be rebased and re-tested before release")
    released, kept = [], []
    for n in changed:
        if n.startswith("collections_app/"):
            shutil.copy2(ws / n, settings.deployed / n); released.append(n)
        elif n.startswith("tests/test_repro_"):
            reg = settings.deployed / "regression_tests"; reg.mkdir(exist_ok=True)
            shutil.copy2(ws / n, reg / Path(n).name); kept.append(n)
    return {"released": released, "regression_tests_kept": kept}


def reset_deployed(settings):
    if settings.deployed.exists():
        shutil.rmtree(settings.deployed)
    shutil.copytree(SANDBOX_SRC / "collections_app", settings.deployed / "collections_app")


TOOL_FUNCS = {
    "search_logs": search_logs, "query_db": query_db, "read_config": read_config, "read_rules": read_rules,
    "deploy_history": deploy_history, "job_runs": job_runs, "code_search": code_search, "read_source": read_source,
    "call_sandbox_api": call_sandbox_api, "agent_activity": agent_activity,
    "workspace_write": workspace_write, "run_tests": run_tests, "open_pr": open_pr,
}
