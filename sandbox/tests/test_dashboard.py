from collections_app import dashboard


def p(ts, amount, reversed_=0, reversed_amount=0.0):
    return {"ts": ts, "amount": amount, "reversed": reversed_, "reversed_amount": reversed_amount}


def test_daily_total_daytime_payments():
    rows = [p("2026-12-11T07:30:00Z", 1000), p("2026-12-11T10:00:00Z", 500), p("2026-12-12T07:00:00Z", 999)]
    assert dashboard.daily_total(rows, "2026-12-11") == 1500


def test_partial_refund_counted_net():
    rows = [p("2026-12-09T11:00:00Z", 8000, 1, 3000)]
    assert dashboard.daily_total(rows, "2026-12-09") == 5000


def test_monthly_total_daytime():
    rows = [p("2026-12-01T08:00:00Z", 100), p("2026-12-15T08:00:00Z", 200), p("2026-11-30T08:00:00Z", 50)]
    assert dashboard.monthly_total(rows, "2026-12") == 300


def test_empty_day_is_zero():
    assert dashboard.daily_total([], "2026-12-11") == 0
