"""X API v2 orqali qo'shilgan akkauntlardagi yangi postlarni kuzatish."""

import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "X API ulanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False


def _token():
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("X_BEARER_TOKEN", "").strip()
    if not token:
        raise RuntimeError("X_BEARER_TOKEN kiritilmagan.")
    return token


def _scan(days=1, since=None, notify=False):
    token = _token()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute("SELECT * FROM sources WHERE platform='twitter' AND enabled=1").fetchall()
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not sources:
        conn.close()
        return 0, "X akkaunti manba sifatida qo'shilmagan."
    if not keywords:
        conn.close()
        return 0, "X uchun kalit so'z qo'shilmagan."
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    found, errors = 0, []
    for source in sources:
        handle = (source["name"] or source["url"] or "").strip().split("/")[-1].lstrip("@")
        if not handle:
            continue
        for keyword in keywords:
            try:
                query = f"from:{handle} {keyword} -is:retweet"
                response = requests.get(
                    "https://api.x.com/2/tweets/search/recent",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"query": query, "max_results": 10, "tweet.fields": "created_at"},
                    timeout=30,
                )
                if not response.ok:
                    errors.append(response.json().get("detail") or response.json().get("title") or f"HTTP {response.status_code}")
                    continue
                for tweet in response.json().get("data", []):
                    try:
                        published = datetime.fromisoformat(tweet["created_at"].replace("Z", "+00:00"))
                    except (KeyError, ValueError):
                        continue
                    if published < cutoff:
                        continue
                    url = f"https://x.com/{handle}/status/{tweet.get('id', '')}"
                    if conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
                        continue
                    text = tweet.get("text") or "X posti"
                    conn.execute(
                        "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("twitter", "@" + handle, keyword, text.replace("\n", " ")[:160], text, url, "neutral", published.isoformat(), datetime.now(timezone.utc).isoformat()),
                    )
                    found += 1
                    if notify:
                        send_notification("X (Twitter)", "@" + handle, keyword, text, url)
                conn.commit()
            except Exception as exc:
                errors.append(type(exc).__name__)
    conn.close()
    if errors:
        return found, f"X API xatosi: {errors[0]}"
    return found, f"X skanerlashi tugadi: {found} ta mos post topildi."


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since, notify)
    except Exception as exc:
        state["last_message"] = f"X API xatosi: {exc}"
    finally:
        state["running"] = False
        if _lock.locked():
            _lock.release()


def _auto_worker(interval_seconds):
    cursor = datetime.now(timezone.utc)
    time.sleep(90)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="X avtomatik tekshirilmoqda...")
            _run_scan(1, cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_twitter_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "X skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="X skanerlanmoqda...")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return True, "X skanerlashi boshlandi."


def start_auto_twitter_monitoring(interval_seconds=900):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
