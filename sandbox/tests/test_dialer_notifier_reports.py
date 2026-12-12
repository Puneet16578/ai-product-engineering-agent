from collections_app import dialer, notifier, reports

CFG = {"calling_window_start": "08:00", "calling_window_end": "19:00"}


def test_call_inside_window_allowed():
    assert dialer.can_call("10:15", CFG) == (True, "OK")


def test_call_after_window_blocked():
    assert dialer.can_call("19:05", CFG) == (False, "OUTSIDE_CALLING_WINDOW")


def test_team_override_window():
    cfg = dict(CFG, **{"calling_window_end.team_x": "18:00"})
    assert dialer.can_call("18:30", cfg, "team_x")[0] is False
    assert dialer.can_call("18:30", cfg, "team_y")[0] is True


def test_notifier_expired_key():
    r = notifier.send_template({"whatsapp_api_key_expires_at": "2026-12-01"}, "2026-12-12", "t", "9999")
    assert r["status"] == 401


def test_export_masks_phone():
    out = reports.export_csv([{"ts": "x", "amount": 1, "customer_phone": "9876543210"}], mask=True)
    assert "9876543210" not in out and "98******10" in out
