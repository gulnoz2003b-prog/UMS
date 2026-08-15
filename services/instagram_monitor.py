"""Instagram Business/Creator akkauntini Meta Graph API orqali kuzatish."""

import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

from services.media_ai import enqueue_media
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "Instagram API ulanmagan.", "found": 0}
_lock = threading.Lock()
_auto_started = False


def _queue_media_for_ai(item, source_name, permalink, published_at):
    """Yangi Instagram rasm/video faylini lokal AI navbatiga beradi."""
    media_type = str(item.get("media_type") or "").upper()
    media_url = item.get("media_url") or item.get("thumbnail_url")
    if not media_url:
        return False
    job_type = "video" if media_type == "VIDEO" else "image"
    try:
        response = requests.get(media_url, timeout=35)
        response.raise_for_status()
        if len(response.content) > 80 * 1024 * 1024:
            return False
        media_dir = BASE_DIR / "instance" / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        suffix = ".mp4" if job_type == "video" else ".jpg"
        file_path = media_dir / f"instagram_{item.get('id', 'media')}{suffix}"
        file_path.write_bytes(response.content)
        enqueue_media(str(file_path), job_type, source_name, permalink, published_at)
        return True
    except requests.RequestException:
        return False


def _settings():
    load_dotenv(BASE_DIR / ".env")
    account_id = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "").strip()
    # Facebook Page tokeni Instagram Business akkaunti uchun ham ishlashi mumkin.
    token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip() or os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
    if not account_id or not token:
        raise RuntimeError("INSTAGRAM_BUSINESS_ACCOUNT_ID yoki INSTAGRAM_ACCESS_TOKEN kiritilmagan.")
    return account_id, token


def _graph(path, token, **params):
    response = requests.get(
        f"https://graph.facebook.com/v22.0/{path.lstrip('/')}",
        params={"access_token": token, **params}, timeout=30,
    )
    if not response.ok:
        try:
            message = response.json().get("error", {}).get("message", f"HTTP {response.status_code}")
        except ValueError:
            message = f"HTTP {response.status_code}"
        raise RuntimeError(message)
    return response.json()


def _external_anchor():
    """Business Discovery uchun Facebook Graph API dagi asosiy IG Business ID."""
    load_dotenv(BASE_DIR / ".env", override=True)
    token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
    page_id = os.getenv("FACEBOOK_PAGE_ID", "").strip()
    manual_anchor = os.getenv("INSTAGRAM_GRAPH_ACCOUNT_ID", "").strip()
    if not token:
        raise RuntimeError("Tashqi Instagram manbalari uchun FACEBOOK_PAGE_ACCESS_TOKEN kerak.")
    if manual_anchor:
        return manual_anchor, token
    if not page_id:
        raise RuntimeError("Tashqi Instagram manbalari uchun FACEBOOK_PAGE_ID kerak.")
    account = (_graph(page_id, token, fields="instagram_business_account").get("instagram_business_account") or {})
    if not account.get("id"):
        raise RuntimeError("Facebook Page ga Instagram Business akkaunt ulanmagan. Avval Meta Business Suite orqali ulang.")
    return str(account["id"]), token


def _instagram_username(source):
    url = (source["url"] or "").strip()
    if url:
        parsed = urlparse(url if "://" in url else "https://" + url)
        parts = [part for part in parsed.path.split("/") if part]
        if parts:
            return parts[0].lstrip("@").split("?")[0]
    return (source["name"] or "").strip().lstrip("@").split()[0]


def _store_matching_media(conn, items, source_name, keywords, cutoff, notify):
    found = 0
    for item in items:
        try:
            published = datetime.fromisoformat((item.get("timestamp") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if published < cutoff:
            continue
        url = item.get("permalink") or f"https://www.instagram.com/p/{item.get('id', '')}/"
        if notify:
            _queue_media_for_ai(item, source_name, url, published.astimezone(timezone.utc).isoformat())
        caption = item.get("caption") or ""
        keyword = next((word for word in keywords if word in caption.lower()), None)
        if not keyword or conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
            continue
        title = caption.replace("\n", " ").strip()[:160] or "Instagram posti"
        conn.execute(
            "INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("instagram", source_name, keyword, title, caption, url, "neutral", published.astimezone(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
        )
        found += 1
        if notify:
            send_notification("Instagram", source_name, keyword, title, url)
    return found


def _scan_external_sources(conn, keywords, cutoff, notify):
    anchor_id, token = _external_anchor()
    sources = conn.execute("SELECT id,name,url FROM sources WHERE platform='instagram' AND enabled=1 ORDER BY id").fetchall()
    found, errors = 0, []
    for source in sources:
        username = _instagram_username(source)
        if not username:
            errors.append(f"{source['name']}: username topilmadi")
            continue
        fields = f"business_discovery.username({username}){{id,username,name,media.limit(50){{id,caption,media_type,media_url,thumbnail_url,permalink,timestamp}}}}"
        try:
            discovery = _graph(anchor_id, token, fields=fields).get("business_discovery") or {}
            media = (discovery.get("media") or {}).get("data") or []
            name = discovery.get("name") or ("@" + discovery.get("username", username))
            found += _store_matching_media(conn, media, name, keywords, cutoff, notify)
        except RuntimeError as exc:
            errors.append(f"@{username}: {exc}")
    return found, errors


def _scan(days=1, since=None, notify=False):
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    if not keywords:
        conn.close()
        return 0, "Instagram uchun kalit so'z qo'shilmagan."
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=days))
    external_sources = conn.execute("SELECT count(*) FROM sources WHERE platform='instagram' AND enabled=1").fetchone()[0]
    if external_sources:
        try:
            found, errors = _scan_external_sources(conn, keywords, cutoff, notify)
            conn.commit()
            suffix = f" {len(errors)} ta manba ruxsat/xato sabab o'qilmadi." if errors else ""
            return found, f"Instagram manbalari skanerlandi: {found} ta mos post topildi.{suffix}"
        finally:
            conn.close()

    account_id, token = _settings()
    # Instagram Login tokenlari graph.instagram.com, Facebook Page tokenlari
    # esa Graph API orqali ishlaydi. Ikkala rasmiy ulanish turi qo'llab-quvvatlanadi.
    api_base = "https://graph.instagram.com" if token.startswith("IG") else "https://graph.facebook.com/v22.0"
    response = requests.get(
        f"{api_base}/{account_id}/media",
        params={"fields": "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp", "limit": 50, "access_token": token},
        timeout=30,
    )
    if not response.ok:
        detail = response.json().get("error", {}).get("message", f"HTTP {response.status_code}")
        raise RuntimeError(detail)
    found = _store_matching_media(conn, response.json().get("data", []), "Instagram Business", keywords, cutoff, notify)
    conn.commit()
    conn.close()
    return found, f"Instagram skanerlashi tugadi: {found} ta mos post topildi."


def _run_scan(days=1, since=None, notify=False):
    try:
        state["found"], state["last_message"] = _scan(days, since, notify)
    except Exception as exc:
        state["last_message"] = f"Instagram API xatosi: {exc}"
    finally:
        state["running"] = False
        if _lock.locked():
            _lock.release()


def _auto_worker(interval_seconds):
    cursor = datetime.now(timezone.utc)
    time.sleep(60)
    while True:
        if _lock.acquire(blocking=False):
            state.update(running=True, last_message="Instagram avtomatik tekshirilmoqda...")
            _run_scan(1, cursor, notify=True)
            cursor = datetime.now(timezone.utc)
        time.sleep(interval_seconds)


def start_instagram_scan(days=1):
    if not _lock.acquire(blocking=False):
        return False, "Instagram skanerlashi allaqachon ishlayapti."
    state.update(running=True, last_message="Instagram skanerlanmoqda...")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return True, "Instagram skanerlashi boshlandi."


def start_auto_instagram_monitoring(interval_seconds=900):
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    try:
        _settings()
        state["last_message"] = "Instagram API ulangan. Yangi postlar avtomatik kuzatiladi."
    except RuntimeError as exc:
        state["last_message"] = f"Instagram API ulanmagan: {exc}"
    threading.Thread(target=_auto_worker, args=(interval_seconds,), daemon=True).start()
