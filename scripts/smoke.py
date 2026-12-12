"""Quick end-to-end smoke run of the five mandatory scenarios (offline mode)."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("LLM_MODE", "offline")

from app.config import Settings  # noqa: E402
from app.platform import Platform  # noqa: E402


def show(p, cid, title):
    c = p.store.get_case(cid)
    print(f"\n=== {title}: {cid} stage={c['stage']} status={c['status']} type={c['top_type']} "
          f"pending={(c['state'].get('pending') or {}).get('kind')}")
    for m in p.store.messages(cid):
        print(f"  [{m['sender']}] {m['text'][:400]}")


def main():
    rt = Path(tempfile.mkdtemp(prefix="smoke_"))
    p = Platform(Settings(rt), fresh=True)

    # Scenario 1
    c1 = p.create_case("priya", "The collection dashboard is showing incorrect numbers.")
    p.post_message(c1, "priya", "Yesterday's total is about 38,000 lower than the bank statement.")
    show(p, c1, "S1 before merge")
    p.merge_pr(c1, "dev")
    p.post_message(c1, "priya", "Yes, it matches the bank statement now, thanks")
    show(p, c1, "S1 final")

    # Scenario 3
    c3 = p.create_case("rahul", "The system is not allowing agents to call customers after 7 PM. Please fix this.")
    show(p, c3, "S3")

    # Scenario 5 (fresh world so the deployed dashboard still has the reversal bug)
    p5 = Platform(Settings(Path(tempfile.mkdtemp(prefix="smoke5_"))), fresh=True)
    c5 = p5.create_case("priya", "Collection dashboard total for 9 Dec is wrong.")
    p5.post_message(c5, "priya", "It is higher than the finance report by 15,000; looks like reversed payments are included.")
    show(p5, c5, "S5")

    # Scenario 2
    c2 = p.create_case("meera", "We need AI to improve agent productivity.")
    show(p, c2, "S2 questions")
    p.post_message(c2, "meera", "Calls per hour matters most, target 15% up. Both teams, this quarter.")
    show(p, c2, "S2 PRD")

    # Scenario 4
    c4 = p.create_case("ops_head", "We need an option to download reports with full customer phone numbers.")
    p.post_message(c4, "ops_head", "Daily payments report, used by ops leads to call back customers.")
    apr = p.store.get_case(c4)["state"]["pending"]
    print("S4 pending:", apr)
    if apr and apr.get("kind") == "approval":
        p.decide_approval(apr["approval_id"], "arjun", True, "ok")
    r = p.add_requirement(c4, "kavya", "Exports must mask customer phone numbers.")
    print("S4 conflict:", r)
    print(p.resolve_conflict(r["approval"], "arjun", "compromise", "Mask by default; full numbers only for authorised roles, access logged", "compliance"))
    print(p.resolve_conflict(r["approval"], "kavya", "compromise", None, "agree"))
    for e in p.ledger(c4):
        print("  ledger", e["id"], e["status"], e["statement"][:70], "superseded_by=", e["superseded_by"])
    show(p, c4, "S4")
    print("\nmetrics", p.metrics())


if __name__ == "__main__":
    main()
