import os
import re
import sqlite3
import threading
import time
from math import ceil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "YouTube hali skanerlanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False
_uploads_cache = {}


def _key():
    load_dotenv(BASE_DIR / ".env")
    key = os.getenv("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY .env faylida to‘ldirilmagan.")
    return key


def _channel_info(identifier, key):
    value = identifier.strip().rstrip("/")
    direct = re.search(r"(UC[a-zA-Z0-9_-]{20,})", value)
    if direct:
        channel_id = direct.group(1)
        response = requests.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "contentDetails", "id": channel_id, "key": key}, timeout=20)
        response.raise_for_status()
        items = response.json().get("items", [])
        if not items:
            raise RuntimeError(f"YouTube kanali topilmadi: {identifier}")
        return channel_id, items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    handle = value.split("@")[-1] if "@" in value else ""
    if not handle:
        raise RuntimeError("YouTube manbasi Channel ID (UC...) yoki @handle bo‘lishi kerak.")
    response = requests.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "id,contentDetails", "forHandle": handle, "key": key}, timeout=20)
    response.raise_for_status()
    items = response.json().get("items", [])
    if not items:
        raise RuntimeError(f"YouTube kanali topilmadi: {identifier}")
    return items[0]["id"], items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def _uploads_playlist(source, key):
    """Kanal uploads playlistini keshlab, har minutda ortiqcha API so'rovi yubormaydi."""
    identifier = (source["url"] or source["name"] or "").strip()
    cached = _uploads_cache.get(source["id"])
    if cached and cached[0] == identifier:
        return cached[1]
    _channel_id, uploads_id = _channel_info(identifier, key)
    _uploads_cache[source["id"]] = (identifier, uploads_id)
    return uploads_id


def _safe_poll_interval(requested_seconds):
    """Kanal ko'paysa YouTube API kunlik quota'sini avtomatik asraydi."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        source_count = conn.execute("SELECT count(*) FROM sources WHERE platform='youtube' AND enabled=1").fetchone()[0]
        conn.close()
    except sqlite3.Error:
        source_count = 1
    # playlistItems chaqiruvi 1 quota birlik; 8 000 birlik kunlik xavfsiz zaxira.
    quota_seconds = ceil(86400 * max(source_count, 1) / 8000)
    return max(int(requested_seconds), quota_seconds)


def _scan(days, since=None, notify=False):
    key = _key()
    conn = sqlite3.connect(DB_PATH, timeout=30); conn.row_factory = sqlite3.Row; conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute("SELECT * FROM sources WHERE platform='youtube' AND enabled=1").fetchall()
    keywords = [r["value"].lower().strip() for r in conn.execute("SELECT value FROM keywords").fetchall()]
    if not sources: conn.close(); return 0, "YouTube manbasi qo‘shilmagan."
    if not keywords: conn.close(); return 0, "Kalit so‘z qo‘shilmagan."
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    found, errors, disabled = 0, [], []
    for source in sources:
        try:
            uploads_id = _uploads_playlist(source, key)
            response = requests.get("https://www.googleapis.com/youtube/v3/playlistItems", params={"part": "snippet,contentDetails", "playlistId": uploads_id, "maxResults": 50, "key": key}, timeout=30)
            response.raise_for_status()
            for item in response.json().get("items", []):
                snippet = item.get("snippet", {})
                published = snippet.get("publishedAt", "")
                try:
                    published_dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if published_dt < cutoff:
                    continue
                title, description = snippet.get("title", "YouTube video"), snippet.get("description", "")
                text = f"{title}\n{description}".lower()
                matched = next((keyword for keyword in keywords if keyword in text), None)
                if not matched:
                    continue
                video_id = item.get("contentDetails", {}).get("videoId")
                if not video_id:
                    continue
                url = f"https://www.youtube.com/watch?v={video_id}"
                if conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
                    continue
                conn.execute("INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)", ("youtube", source["name"], matched, title, description, url, "neutral", published, datetime.now(timezone.utc).isoformat()))
                found += 1
                if notify:
                    send_notification("YouTube", source["name"], matched, title, url)
            conn.commit()
        except requests.HTTPError as exc:
            response = exc.response
            reason = "YouTube API ruxsati yoki quota xatosi"
            if response is not None:
                try:
                    details = response.json().get("error", {})
                    reason = details.get("message", reason)
                except ValueError:
                    reason = f"HTTP {response.status_code}"
                if response.status_code == 404 and "playlistId" in reason:
                    conn.execute("UPDATE sources SET enabled=0 WHERE id=?", (source["id"],))
                    conn.commit()
                    _uploads_cache.pop(source["id"], None)
                    disabled.append(source["name"])
                    print(f"YouTube manbasi o‘chirildi ({source['name']}): ochiq video playlisti yo‘q")
                    continue
            errors.append(reason)
            print(f"YouTube kanal xatosi ({source['name']}): {reason}")
        except Exception as exc:
            errors.append("Kanal yoki tarmoq xatosi")
            print(f"YouTube kanal xatosi ({source['name']}): {type(exc).__name__}")
    conn.close()
    if errors:
        return found, f"YouTube API xatosi: {errors[0]}"
    if disabled:
        return found, f"YouTube skanerlashi tugadi: {found} ta mos video topildi. {', '.join(disabled)} manbasi ochiq videolar bermagani uchun to‘xtatildi."
    return found, f"YouTube skanerlashi tugadi: {found} ta mos video topildi."


def _run_scan(days, since=None, notify=False):
    try: state["found"], state["last_message"] = _scan(days, since=since, notify=notify)
    except Exception as exc: state["last_message"] = f"Xato: {exc}"
    finally: state["running"] = False; _lock.release()


def _worker(days):
    _run_scan(days)


def start_youtube_scan(days=1):
    if not _lock.acquire(blocking=False): return False, "YouTube skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="YouTube kanallari skanerlanmoqda...")
    threading.Thread(target=_worker, args=(days,), daemon=True).start()
    return True, "YouTube skanerlashi boshlandi. Sahifani birozdan keyin yangilang."


def _auto_worker(interval_seconds):
    # Avtomatik rejim faqat dastur ishga tushganidan keyingi videolarni oladi.
    # Qayta yuklash paytida chiqqan yangi video yo'qolib qolmasin. Faqat qisqa
    # 10 daqiqalik xavfsiz oraliq olinadi; dublikatlar URL bo'yicha saqlanmaydi.
    grace_seconds = min(max(interval_seconds * 2, 300), 600)
    cursor = datetime.now(timezone.utc) - timedelta(seconds=grace_seconds)
    # Dastur ishga tushishi bilan tezkor birinchi tekshiruv boshlanadi.
    time.sleep(5)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="YouTube avtomatik tekshirilmoqda...")
            _run_scan(days=1, since=cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(_safe_poll_interval(interval_seconds))


def start_auto_youtube_monitoring(interval_seconds=60):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
