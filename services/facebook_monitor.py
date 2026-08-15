import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from dotenv import load_dotenv
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "Facebook hali skanerlanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False


def _settings():
    load_dotenv(BASE_DIR / ".env")
    page_id = os.getenv("FACEBOOK_PAGE_ID", "").strip()
    token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not token:
        raise RuntimeError("FACEBOOK_PAGE_ID yoki FACEBOOK_PAGE_ACCESS_TOKEN .env faylida to‘ldirilmagan.")
    return page_id, token


def _graph(path, token, **params):
    # API versiyasi aniq ko'rsatilmasa Meta eskirgan standart versiyani
    # tanlashi mumkin. Kerak bo'lsa .env orqali almashtirish ham mumkin.
    version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "v22.0").strip().strip("/") or "v22.0"
    response = requests.get(
        f"https://graph.facebook.com/{version}/{path.lstrip('/')}",
        params={"access_token": token, **params},
        timeout=30,
    )
    if not response.ok:
        try:
            message = response.json().get("error", {}).get("message", "Meta Graph API xatosi")
        except ValueError:
            message = f"HTTP {response.status_code}"
        raise RuntimeError(message)
    return response.json()


def _page_info(page_id, token):
    data = _graph(page_id, token, fields="id,name")
    return data.get("id") or page_id, data.get("name") or "Facebook Page"


def _resolve_page(source, token):
    """Kiritilgan Facebook Page havolasini Graph API Page ID ga aylantiradi."""
    source_url = (source["url"] or "").strip()
    try:
        if source_url:
            normalized = source_url if "://" in source_url else f"https://facebook.com/{source_url.lstrip('@')}"
            parsed = urlparse(normalized)
            query_id = parse_qs(parsed.query).get("id", [""])[0].strip()
            path_parts = [part for part in parsed.path.split("/") if part]
            path_id = path_parts[0] if path_parts else ""

            # Raqamli Page ID va profile.php?id=... URL'lari URL lookup'ga
            # yuborilmaydi. Bu o'zimizning Page manbasi bilan ham aniq ishlaydi.
            if query_id.isdigit():
                target = query_id
            elif path_id.isdigit():
                target = path_id
            else:
                # Page username yoki to'liq facebook.com URL uchun Meta URL lookup.
                target = normalized
            data = _graph(target, token, fields="id,name") if target.isdigit() else _graph("", token, id=target, fields="id,name")
        else:
            parsed = urlparse("https://facebook.com/" + (source["name"] or "").lstrip("@"))
            slug = parsed.path.strip("/").split("/")[0]
            if not slug:
                raise RuntimeError("Facebook Page havolasi yoki nomi bo'sh.")
            data = _graph(slug, token, fields="id,name")
        return data.get("id"), data.get("name") or source["name"] or "Facebook Page"
    except RuntimeError as exc:
        raise RuntimeError(f"{source['name']}: {exc}")


def _monitored_pages(conn, own_page_id, token):
    """Manbalar oynasida yoqilgan har bir Facebook Page qaytariladi."""
    rows = conn.execute(
        "SELECT id,name,url FROM sources WHERE platform='facebook' AND enabled=1 ORDER BY id"
    ).fetchall()
    if not rows:
        page_id, name = _page_info(own_page_id, token)
        return [(page_id, name)], []
    pages, errors, seen = [], [], set()
    for source in rows:
        try:
            page_id, name = _resolve_page(source, token)
            if page_id and page_id not in seen:
                seen.add(page_id)
                pages.append((page_id, name))
        except RuntimeError as exc:
            errors.append(str(exc))
    return pages, errors


def _scan(days=1, since=None, notify=False):
    page_id, token = _settings()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not keywords:
        conn.close()
        return 0, "Facebook uchun kalit so‘z qo‘shilmagan."

    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    found = 0
    pages, source_errors = _monitored_pages(conn, page_id, token)
    for monitored_id, page_name in pages:
        try:
            data = _graph(
                f"{monitored_id}/posts",
                token,
                fields="id,message,created_time,permalink_url,attachments{media_type,url,title,description}",
                limit=100,
                since=int(cutoff.timestamp()),
            )
        except RuntimeError as exc:
            source_errors.append(f"{page_name}: {exc}")
            continue
        for post in data.get("data", []):
            created = post.get("created_time", "")
            try:
                created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if created_dt < cutoff:
                continue
            attachments = post.get("attachments", {}).get("data", [])
            attachment_text = "\n".join(
                f"{item.get('title', '')}\n{item.get('description', '')}" for item in attachments
            )
            content = (post.get("message", "") + "\n" + attachment_text).strip()
            keyword = next((word for word in keywords if word in content.lower()), None)
            if not keyword:
                continue
            post_id = post.get("id", "")
            url = post.get("permalink_url") or (f"https://www.facebook.com/{post_id}" if post_id else "")
            dedupe_url = url or f"facebook:{post_id}"
            if conn.execute("SELECT id FROM results WHERE url=?", (dedupe_url,)).fetchone():
                continue
            title = content.splitlines()[0][:160] if content else "Facebook posti"
            conn.execute(
                "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("facebook", page_name, keyword, title, content, dedupe_url, "neutral", created_dt.isoformat(), datetime.now(timezone.utc).isoformat()),
            )
            found += 1
            if notify:
                send_notification("Facebook", page_name, keyword, title, url)
    conn.commit()
    conn.close()
    if source_errors:
        details = "; ".join(source_errors[:2])
        suffix = f" {len(source_errors)} ta manba ruxsat/xato sabab o'qilmadi: {details}"
    else:
        suffix = ""
    return found, f"Facebook skanerlashi tugadi: {found} ta mos post topildi.{suffix}"


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days=days, since=since, notify=notify)
    except Exception as exc:
        state["last_message"] = f"Facebook API xatosi: {exc}"
        print(state["last_message"])
    finally:
        state["running"] = False
        _lock.release()


def start_facebook_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "Facebook skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="Facebook sahifasi skanerlanmoqda...")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return True, "Facebook skanerlashi boshlandi. Sahifani birozdan keyin yangilang."


def _auto_worker(interval_seconds):
    cursor = datetime.now(timezone.utc)
    time.sleep(60)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="Facebook avtomatik tekshirilmoqda...")
            _run_scan(days=1, since=cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_auto_facebook_monitoring(interval_seconds=900):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
