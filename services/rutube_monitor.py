"""Ochiq RuTube kanallaridagi yangi videolarni kalit so'z bo'yicha kuzatish."""

import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "RuTube hali skanerlanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False
HEADERS = {"User-Agent": "UMS-Monitor/1.0 (+local monitoring)"}


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _channel_id(value):
    match = re.search(r"rutube\.ru/channel/(\d+)", value or "", re.IGNORECASE)
    if match:
        return match.group(1)
    if (value or "").strip().isdigit():
        return value.strip()
    raise RuntimeError("RuTube manbasi https://rutube.ru/channel/123456/ ko'rinishida bo'lsin.")


def _when(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _videos(source):
    channel_id = _channel_id(source["url"] or source["name"])
    # RUTUBE ochiq kanal videos endpointi. "results" kaliti turli versiyalarda
    # saqlanadi, shuning uchun quyida bir nechta javob shakli qo'llab-quvvatlanadi.
    response = requests.get(
        f"https://rutube.ru/api/video/person/{channel_id}/",
        params={"page": 1, "limit": 50, "origin": "rt"}, headers=HEADERS, timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    return payload.get("results") or payload.get("items") or payload.get("data") or []


def _scan(days=1, since=None, notify=False):
    conn = _db()
    sources = conn.execute("SELECT * FROM sources WHERE platform='rutube' AND enabled=1").fetchall()
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not sources:
        conn.close(); return 0, "RuTube manbasi qo'shilmagan."
    if not keywords:
        conn.close(); return 0, "Kalit so'z qo'shilmagan."
    cutoff = since or datetime.now(timezone.utc) - timedelta(days=days)
    found, errors = 0, []
    for source in sources:
        try:
            for item in _videos(source):
                title = str(item.get("title") or "RuTube video")
                description = str(item.get("description") or "")
                text = f"{title}\n{description}".lower()
                keyword = next((word for word in keywords if word in text), None)
                if not keyword:
                    continue
                published = _when(item.get("publication_ts") or item.get("created_ts") or item.get("created_at"))
                if published < cutoff:
                    continue
                video_id = item.get("id") or item.get("video_id") or item.get("uuid")
                url = item.get("video_url") or (f"https://rutube.ru/video/{video_id}/" if video_id else source["url"])
                if conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
                    continue
                conn.execute(
                    "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("rutube", source["name"], keyword, title, description, url, "neutral", published.isoformat(), datetime.now(timezone.utc).isoformat()),
                )
                found += 1
                if notify:
                    send_notification("RuTube", source["name"], keyword, title, url)
            conn.commit()
        except Exception as exc:
            errors.append(source["name"])
            print(f"RuTube kanal xatosi ({source['name']}): {type(exc).__name__}: {str(exc)[:120]}")
    conn.close()
    if errors and not found:
        return 0, f"RuTube manba xatosi: {', '.join(errors[:2])}. Havola yoki tarmoqni tekshiring."
    return found, f"RuTube skanerlashi tugadi: {found} ta mos video topildi." + (f" ({len(errors)} ta manba xato berdi)" if errors else "")


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since, notify=notify)
    except Exception as exc:
        state["last_message"] = f"Xato: {exc}"
    finally:
        state["running"] = False
        if _lock.locked():
            _lock.release()


def start_rutube_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "RuTube skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="RuTube kanallari skanerlanmoqda...")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return True, "RuTube skanerlashi boshlandi."


def _auto_worker(interval_seconds):
    cursor = datetime.now(timezone.utc)
    time.sleep(60)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="RuTube avtomatik tekshirilmoqda...")
            _run_scan(days=1, since=cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_auto_rutube_monitoring(interval_seconds=1800):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
