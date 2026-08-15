"""DevSMS orqali UMS ning muhim topilmalari uchun SMS bildirishnomasi."""

import os
from pathlib import Path

import requests
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parents[1]
API_URL = "https://devsms.uz/api/send_sms.php"


def _settings():
    load_dotenv(BASE_DIR / ".env", override=True)
    enabled = os.getenv("SMS_NOTIFY_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    return (
        enabled,
        os.getenv("DEVSMS_API_TOKEN", "").strip(),
        os.getenv("SMS_NOTIFY_PHONE", "").strip().replace("+", "").replace(" ", ""),
    )


def send_sms_notification(text):
    """SMS yuboradi. Sozlanmagan bo'lsa monitoringni to'xtatmaydi."""
    enabled, token, phone = _settings()
    if not enabled:
        return False, "SMS bildirishnomasi o'chirilgan."
    if not token or not phone:
        return False, "DEVSMS_API_TOKEN yoki SMS_NOTIFY_PHONE to'ldirilmagan."
    try:
        response = requests.post(
            API_URL,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"phone": phone, "message": (text or "UMS yangi topilma")[:900]},
            timeout=20,
        )
        payload = response.json()
        if response.ok and payload.get("success"):
            return True, "SMS yuborildi."
        return False, str(payload.get("error") or payload.get("message") or f"HTTP {response.status_code}")
    except (requests.RequestException, ValueError) as exc:
        return False, f"DevSMS xatosi: {type(exc).__name__}"
