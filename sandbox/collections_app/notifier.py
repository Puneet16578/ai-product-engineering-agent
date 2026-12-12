"""WhatsApp notifier: sends approved templates through a mock provider."""
from __future__ import annotations


def send_template(config: dict, today: str, template: str, phone: str) -> dict:
    if config.get("whatsapp_template_status", "approved") != "approved":
        return {"ok": False, "status": 400, "error": "TEMPLATE_NOT_APPROVED"}
    if config.get("whatsapp_api_key_expires_at", "9999-12-31") < today:
        return {"ok": False, "status": 401, "error": "AUTH_KEY_EXPIRED"}
    return {"ok": True, "status": 200, "template": template, "to": phone}
