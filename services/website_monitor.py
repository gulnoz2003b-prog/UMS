import html
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "Web manbalar hali skanerlanmagan.", "found": 0, "new_alerts": 0, "last_checked": "—"}
_lock = threading.Lock()
_auto_started = False


def _clean(text):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def _date(value):
    if not value:
        return datetime.now(timezone.utc)
    try:
        parsed = parsedate_to_datetime(value)
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc)
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=timezone.utc)
        except ValueError:
            return datetime.now(timezone.utc)


def _feed_items(feed):
    root = ET.fromstring(feed)
    atom = "{http://www.w3.org/2005/Atom}"
    items = []
    for node in root.findall(".//item"):
        items.append((node.findtext("title", ""), node.findtext("link", ""), node.findtext("description", ""), node.findtext("pubDate", "")))
    for node in root.findall(f".//{atom}entry"):
        link = ""
        for candidate in node.findall(f"{atom}link"):
            if candidate.get("rel", "alternate") == "alternate":
                link = candidate.get("href", "")
                break
        items.append((node.findtext(f"{atom}title", ""), link, node.findtext(f"{atom}summary", "") or node.findtext(f"{atom}content", ""), node.findtext(f"{atom}published", "") or node.findtext(f"{atom}updated", "")))
    return items


def _scan(days, since=None, notify=False):
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute("SELECT * FROM sources WHERE platform='website' AND enabled=1").fetchall()
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not sources:
        conn.close()
        return 0, "Web/RSS manbasi qo‘shilmagan. Avval harbiy manbalarni qo‘shing."
    if not keywords:
        conn.close()
        return 0, "Kalit so‘z qo‘shilmagan. Avval Kalit so‘zlar bo‘limiga so‘z kiriting."
    limit = since or (datetime.now(timezone.utc) - timedelta(days=days))
    found, errors = 0, []
    for source in sources:
        try:
            response = requests.get(source["url"], timeout=25, headers={"User-Agent": "UMS-RSS-Monitor/1.0"})
            response.raise_for_status()
            for title, link, content, published in _feed_items(response.content):
                title, content = _clean(title), _clean(content)
                published_dt = _date(published)
                if published_dt < limit:
                    continue
                keyword = next((word for word in keywords if word in f"{title}\n{content}".lower()), None)
                if not keyword or not link:
                    continue
                if conn.execute("SELECT id FROM results WHERE url=?", (link,)).fetchone():
                    continue
                conn.execute("INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)", ("website", source["name"], keyword, title or "Web xabari", content, link, "neutral", published_dt.isoformat(), datetime.now(timezone.utc).isoformat()))
                found += 1
                if notify:
                    send_notification("Web/RSS", source["name"], keyword, title or "Web xabari", link)
            conn.commit()
        except Exception as exc:
            errors.append(source["name"])
            print(f"Web/RSS manba xatosi ({source['name']}): {type(exc).__name__}")
    conn.close()
    if errors and not found:
        return 0, f"Web manbalardan o‘qib bo‘lmadi: {', '.join(errors[:2])}. Havolalarni tekshiring."
    suffix = f" ({len(errors)} ta manba xato berdi)" if errors else ""
    return found, f"Web/RSS skanerlashi tugadi: {found} ta mos xabar topildi.{suffix}"


def _run_scan(days, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since=since, notify=notify)
        if state["found"]:
            state["new_alerts"] += state["found"]
        state["last_checked"] = datetime.now(timezone(timedelta(hours=5))).strftime("%H:%M")
    except Exception:
        state["last_message"] = "Web/RSS skanerlashda kutilmagan xato yuz berdi."
    finally:
        state["running"] = False
        _lock.release()


def _worker(days):
    _run_scan(days)


def start_website_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "Web/RSS skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="Web/RSS manbalari skanerlanmoqda...")
    threading.Thread(target=_worker, args=(days,), daemon=True).start()
    return True, "Web/RSS skanerlashi boshlandi. Sahifani birozdan keyin yangilang."


def _auto_worker(interval_seconds):
    # Avtomatik rejim faqat ilova ishga tushganidan keyingi yangiliklarni oladi.
    cursor = datetime.now(timezone.utc)
    time.sleep(20)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="Web/RSS manbalari avtomatik tekshirilmoqda...")
            _run_scan(days=1, since=cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_auto_website_monitoring(interval_seconds=600):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
