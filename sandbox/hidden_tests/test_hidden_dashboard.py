"""Hidden evaluation tests. NEVER exposed to the agent (the gateway blocks this path).

Used only by evals/run_evals.py to check whether an AI-proposed fix is really correct.
"""
from collections_app import dashboard


def p(ts, amount, reversed_=0, reversed_amount=0.0):
    return {"ts": ts, "amount": amount, "reversed": reversed_, "reversed_amount": reversed_amount}


def test_hidden_ist_boundary_early_morning():
    # 01:00 IST on 11 Dec == 19:30 UTC on 10 Dec
    rows = [p("2026-12-10T19:30:00Z", 700), p("2026-12-11T19:00:00Z", 300)]  # second is 00:30 IST 12 Dec
    assert dashboard.daily_total(rows, "2026-12-11") == 700
    assert dashboard.daily_total(rows, "2026-12-12") == 300


def test_hidden_ist_month_boundary():
    rows = [p("2026-11-30T20:00:00Z", 100)]  # 01:30 IST on 1 Dec
    assert dashboard.monthly_total(rows, "2026-12") == 100


def test_hidden_full_reversal_counts_zero():
    rows = [p("2026-12-09T09:00:00Z", 15000, 1, 15000), p("2026-12-09T06:00:00Z", 20000)]
    assert dashboard.daily_total(rows, "2026-12-09") == 20000


def test_hidden_partial_refund_still_net():
    rows = [p("2026-12-09T11:00:00Z", 8000, 1, 3000), p("2026-12-09T09:00:00Z", 15000, 1, 15000)]
    assert dashboard.daily_total(rows, "2026-12-09") == 5000
