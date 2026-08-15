"""TikTok Display API orqali ruxsat berilgan akkaunt videolarini kuzatish."""

import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv

from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "TikTok API ulanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False


def _token():
    load_dotenv(BASE_DIR / ".env", override=True)
    _refresh_access_token_if_needed()
    token = os.getenv("TIKTOK_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TIKTOK_ACCESS_TOKEN kiritilmagan.")
    return token


def _settings():
    load_dotenv(BASE_DIR / ".env", override=True)
    return {
        "client_key": os.getenv("TIKTOK_CLIENT_KEY", "").strip(),
        "client_secret": os.getenv("TIKTOK_CLIENT_SECRET", "").strip(),
        "redirect_uri": os.getenv("TIKTOK_REDIRECT_URI", "").strip(),
        "refresh_token": os.getenv("TIKTOK_REFRESH_TOKEN", "").strip(),
        "expires_at": os.getenv("TIKTOK_ACCESS_TOKEN_EXPIRES_AT", "").strip(),
    }


def _save_env(values):
    """TikTok tokenlarini lokal .env fayliga saqlaydi, hech qachon UIga chiqarmaydi."""
    env_path = BASE_DIR / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    updated = set()
    output = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            output.append(f"{key}={values[key]}")
            updated.add(key)
        else:
            output.append(line)
    for key, value in values.items():
        if key not in updated:
            output.append(f"{key}={value}")
    env_path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
    load_dotenv(env_path, override=True)


def get_authorization_url(state_token):
    config = _settings()
    missing = [name for name in ("client_key", "client_secret", "redirect_uri") if not config[name]]
    if missing:
        raise RuntimeError("TikTok sozlamalari to'liq emas: " + ", ".join(missing))
    query = urlencode({
        "client_key": config["client_key"],
        "response_type": "code",
        "scope": "user.info.basic,video.list",
        "redirect_uri": config["redirect_uri"],
        "state": state_token,
    })
    return "https://www.tiktok.com/v2/auth/authorize/?" + query


def exchange_authorization_code(code):
    """TikTok callback code'ini access/refresh tokenga almashtiradi."""
    config = _settings()
    missing = [name for name in ("client_key", "client_secret", "redirect_uri") if not config[name]]
    if missing:
        raise RuntimeError("TikTok sozlamalari to'liq emas.")
    response = requests.post(
        "https://open.tiktokapis.com/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": config["client_key"],
            "client_secret": config["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": config["redirect_uri"],
        },
        timeout=30,
    )
    data = response.json()
    if not response.ok or data.get("error"):
        raise RuntimeError(data.get("error_description") or data.get("error") or f"HTTP {response.status_code}")
    if not data.get("access_token") or not data.get("refresh_token"):
        raise RuntimeError("TikTok access token qaytarmadi.")
    expires = datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 86400)))
    _save_env({
        "TIKTOK_ACCESS_TOKEN": data["access_token"],
        "TIKTOK_REFRESH_TOKEN": data["refresh_token"],
        "TIKTOK_OPEN_ID": data.get("open_id", ""),
        "TIKTOK_ACCESS_TOKEN_EXPIRES_AT": expires.isoformat(),
    })
    state.update(last_message="TikTok ulandi. Yangi videolar avtomatik kuzatiladi.")
    return data.get("scope", "")


def _refresh_access_token_if_needed():
    config = _settings()
    if not config["refresh_token"] or not config["expires_at"]:
        return
    try:
        expires = datetime.fromisoformat(config["expires_at"].replace("Z", "+00:00"))
    except ValueError:
        return
    if expires > datetime.now(timezone.utc) + timedelta(minutes=10):
        return
    response = requests.post(
        "https://open.tiktokapis.com/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": config["client_key"],
            "client_secret": config["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": config["refresh_token"],
        },
        timeout=30,
    )
    data = response.json()
    if not response.ok or data.get("error") or not data.get("access_token"):
        raise RuntimeError(data.get("error_description") or data.get("error") or "TikTok token yangilanmadi.")
    expires = datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 86400)))
    _save_env({
        "TIKTOK_ACCESS_TOKEN": data["access_token"],
        "TIKTOK_REFRESH_TOKEN": data.get("refresh_token") or config["refresh_token"],
        "TIKTOK_OPEN_ID": data.get("open_id", os.getenv("TIKTOK_OPEN_ID", "")),
        "TIKTOK_ACCESS_TOKEN_EXPIRES_AT": expires.isoformat(),
    })


def _scan(days=1, since=None, notify=False):
    token = _token()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not keywords:
        conn.close()
        return 0, "TikTok uchun kalit so'z qo'shilmagan."
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    response = requests.post(
        "https://open.tiktokapis.com/v2/video/list/?fields=id,title,video_description,create_time,share_url",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"max_count": 20},
        timeout=30,
    )
    data = response.json()
    if not response.ok or data.get("error", {}).get("code") not in (None, "ok"):
        detail = data.get("error", {}).get("message") or f"HTTP {response.status_code}"
        raise RuntimeError(detail)
    found = 0
    source_name = "TikTok ulangan akkaunt"
    for video in data.get("data", {}).get("videos", []):
        try:
            published = datetime.fromtimestamp(int(video.get("create_time", 0)), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            continue
        if published < cutoff:
            continue
        title = str(video.get("title") or "TikTok video")
        description = str(video.get("video_description") or "")
        keyword = next((word for word in keywords if word in f"{title}\n{description}".lower()), None)
        if not keyword:
            continue
        url = video.get("share_url") or f"https://www.tiktok.com/video/{video.get('id', '')}"
        if conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
            continue
        conn.execute(
            "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("tiktok", source_name, keyword, title, description, url, "neutral", published.isoformat(), datetime.now(timezone.utc).isoformat()),
        )
        found += 1
        if notify:
            send_notification("TikTok", source_name, keyword, title, url)
    conn.commit()
    conn.close()
    return found, f"TikTok skanerlashi tugadi: {found} ta mos video topildi."


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since, notify)
    except Exception as exc:
        state["last_message"] = f"TikTok API xatosi: {exc}"
    finally:
        state["running"] = False
        if _lock.locked():
            _lock.release()


def _auto_worker(interval_seconds):
    cursor = datetime.now(timezone.utc)
    time.sleep(90)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="TikTok avtomatik tekshirilmoqda...")
            _run_scan(1, cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_tiktok_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "TikTok skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="TikTok skanerlanmoqda...")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return True, "TikTok skanerlashi boshlandi."


def start_auto_tiktok_monitoring(interval_seconds=900):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
