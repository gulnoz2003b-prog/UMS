"""Google News RSS orqali API kalitsiz yangilik monitoringi."""

import html
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode

import requests

from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "Google News RSS tayyor.", "found": 0}
_lock = threading.Lock()
_auto_started = False
HEADERS = {"User-Agent": "UMS-Google-News/1.0"}


def _clean(value):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _published(value):
    try:
        moment = parsedate_to_datetime(value)
        # RSS vaqt zonasi yozilmagan bo'lsa, serverning lokal zonasiga emas,
        # standart UTC ga teng deb olinadi.
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _feed(keyword):
    params = urlencode({"q": keyword, "hl": "uz", "gl": "UZ", "ceid": "UZ:uz"})
    response = requests.get(f"https://news.google.com/rss/search?{params}", headers=HEADERS, timeout=30)
    response.raise_for_status()
    root = ET.fromstring(response.content)
    items = []
    for node in root.findall(".//item"):
        items.append((
            _clean(node.findtext("title", "")),
            node.findtext("link", ""),
            _clean(node.findtext("description", "")),
            _published(node.findtext("pubDate", "")),
            _clean(node.findtext("source", "")) or "Google News",
        ))
    return items


def _scan(days=1, since=None, notify=False):
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    keywords = [row["value"].strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not keywords:
        conn.close()
        return 0, "Google News uchun kalit so'z qo'shilmagan."
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    found, errors = 0, []
    for keyword in keywords:
        try:
            for title, url, content, published, source_name in _feed(keyword):
                if not url or published < cutoff:
                    continue
                if conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
                    continue
                conn.execute(
                    "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("google", source_name, keyword.lower(), title or "Google News", content, url, "neutral", published.isoformat(), datetime.now(timezone.utc).isoformat()),
                )
                found += 1
                if notify:
                    send_notification("Google News", source_name, keyword, title or "Google News", url)
            conn.commit()
        except Exception as exc:
            errors.append(type(exc).__name__)
    conn.close()
    if errors and not found:
        return 0, f"Google News RSS xatosi: {errors[0]}"
    suffix = f" ({len(errors)} ta qidiruv xato berdi)" if errors else ""
    return found, f"Google News RSS skanerlashi tugadi: {found} ta yangi natija topildi.{suffix}"


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since, notify)
    except Exception as exc:
        state["last_message"] = f"Google News RSS xatosi: {type(exc).__name__}"
    finally:
        state["running"] = False
        if _lock.locked():
            _lock.release()


def _auto_worker(interval_seconds):
    # Dastur ishga tushganidan avvalgi Google News postlari umuman olinmaydi.
    cursor = datetime.now(timezone.utc)
    time.sleep(75)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="Google News RSS avtomatik tekshirilmoqda...")
            _run_scan(days=1, since=cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_google_scan(days=1):
    return False, "Google News tarixiy skaneri o‘chirilgan. Faqat yangi xabarlar avtomatik olinadi."


def start_auto_google_monitoring(interval_seconds=3600):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
