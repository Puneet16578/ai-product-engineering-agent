"""Reports: CSV export of payments."""
from __future__ import annotations

import csv
import io

EXPORT_FIELDS = ["ts", "amount", "agent_id", "team", "customer_phone"]


def mask_phone(phone: str) -> str:
    return phone[:2] + "*" * max(0, len(phone) - 4) + phone[-2:] if phone else phone


def export_csv(rows: list[dict], mask: bool = False) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        r = dict(r)
        if mask:
            r["customer_phone"] = mask_phone(r.get("customer_phone", ""))
        w.writerow(r)
    return buf.getvalue()
