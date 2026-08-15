"""Telegram, Facebook Page va Instagram Business uchun alohida post joylash xizmati.

Bu modul monitoring oqimlariga tegmaydi. Har bir joylash publish_jobs navbatidan
olinadi va faqat .env orqali berilgan, foydalanuvchi boshqaradigan akkauntlarga
yuboriladi.
"""

import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
_publish_lock = threading.Lock()
_worker_started = False

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}


def _truncate(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


class PublishError(RuntimeError):
    """Foydalanuvchiga tushunarli nashr qilish xatosi."""


def _env(name, fallback=""):
    load_dotenv(BASE_DIR / ".env", override=True)
    return os.getenv(name, fallback).strip()


def publisher_status():
    """UI uchun maxfiy qiymatlarni oshkor qilmasdan sozlamalar holati."""
    telegram_token = _env("TELEGRAM_PUBLISH_BOT_TOKEN") or _env("TELEGRAM_NOTIFY_BOT_TOKEN")
    return {
        "telegram_bot": bool(telegram_token),
        "telegram": bool(telegram_token and _env("TELEGRAM_PUBLISH_CHAT_ID")),
        "facebook": bool(_env("FACEBOOK_PAGE_ID") and _env("FACEBOOK_PAGE_ACCESS_TOKEN")),
        "instagram": bool(_env("INSTAGRAM_BUSINESS_ACCOUNT_ID") and (_env("INSTAGRAM_ACCESS_TOKEN") or _env("FACEBOOK_PAGE_ACCESS_TOKEN"))),
        "instagram_public_media": bool(_env("PUBLISH_PUBLIC_BASE_URL").startswith("https://")),
    }


def media_kind(media_filename="", media_url=""):
    """Rasm yoki video turini xavfsiz aniqlaydi."""
    path = (media_filename or media_url or "").split("?", 1)[0].lower()
    suffix = Path(path).suffix
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    return ""


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _api_error(response, network_name):
    try:
        payload = response.json()
        detail = (payload.get("error") or {}).get("message") or payload.get("description") or payload.get("message")
    except ValueError:
        detail = ""
    raise PublishError(f"{network_name}: {detail or f'HTTP {response.status_code}'}")


def _public_media_url(media_filename, media_url):
    if media_url:
        if not media_url.startswith("https://"):
            raise PublishError("Instagram uchun media havolasi https:// bilan boshlanishi kerak.")
        return media_url
    base = _env("PUBLISH_PUBLIC_BASE_URL").rstrip("/")
    if not base.startswith("https://"):
        raise PublishError("Instagram rasmi/videosi uchun .env ichiga PUBLISH_PUBLIC_BASE_URL=https://sizning-domeningiz yozilishi kerak.")
    return f"{base}/publisher-media/{quote(media_filename)}"


def _publish_telegram(text, media_filename, media_url, target_override=""):
    token = _env("TELEGRAM_PUBLISH_BOT_TOKEN") or _env("TELEGRAM_NOTIFY_BOT_TOKEN")
    target = (target_override or "").strip() or _env("TELEGRAM_PUBLISH_CHAT_ID")
    if not token or not target:
        raise PublishError("Telegram post sozlamasi to'liq emas: TELEGRAM_PUBLISH_BOT_TOKEN va TELEGRAM_PUBLISH_CHAT_ID kerak.")
    kind = media_kind(media_filename, media_url)
    api = f"https://api.telegram.org/bot{token}"
    payload = {"chat_id": target}
    files = None
    if not kind:
        method = "sendMessage"
        payload["text"] = _truncate(text, 4096)
    else:
        method = "sendPhoto" if kind == "image" else "sendVideo"
        payload["caption"] = _truncate(text, 1024)
        if media_url:
            payload["photo" if kind == "image" else "video"] = media_url
        else:
            path = BASE_DIR / "instance" / "publisher_media" / media_filename
            if not path.is_file():
                raise PublishError("Telegram uchun yuklangan media fayli topilmadi.")
            field = "photo" if kind == "image" else "video"
            files = {field: (path.name, path.open("rb"))}
    try:
        response = requests.post(f"{api}/{method}", data=payload if files else None, json=None if files else payload, files=files, timeout=90)
    finally:
        if files:
            for _, file_data in files.items():
                file_data[1].close()
    if not response.ok:
        _api_error(response, "Telegram")
    data = response.json()
    if not data.get("ok"):
        raise PublishError("Telegram: " + str(data.get("description") or "xabar yuborilmadi"))
    return str((data.get("result") or {}).get("message_id") or "")


def _facebook_request(path, token, data=None, files=None):
    version = _env("FACEBOOK_GRAPH_API_VERSION", "v22.0").strip("/") or "v22.0"
    response = requests.post(
        f"https://graph.facebook.com/{version}/{path.lstrip('/')}",
        data={"access_token": token, **(data or {})}, files=files, timeout=120,
    )
    if not response.ok:
        _api_error(response, "Facebook")
    return response.json()


def _publish_facebook(text, media_filename, media_url):
    page_id, token = _env("FACEBOOK_PAGE_ID"), _env("FACEBOOK_PAGE_ACCESS_TOKEN")
    if not page_id or not token:
        raise PublishError("Facebook post sozlamasi to'liq emas: FACEBOOK_PAGE_ID va FACEBOOK_PAGE_ACCESS_TOKEN kerak.")
    kind = media_kind(media_filename, media_url)
    files = None
    try:
        if kind == "image":
            data = {"caption": text}
            if media_url:
                data["url"] = media_url
            else:
                path = BASE_DIR / "instance" / "publisher_media" / media_filename
                if not path.is_file():
                    raise PublishError("Facebook uchun yuklangan rasm topilmadi.")
                files = {"source": (path.name, path.open("rb"))}
            result = _facebook_request(f"{page_id}/photos", token, data, files)
        elif kind == "video":
            data = {"description": text}
            if media_url:
                data["file_url"] = media_url
            else:
                path = BASE_DIR / "instance" / "publisher_media" / media_filename
                if not path.is_file():
                    raise PublishError("Facebook uchun yuklangan video topilmadi.")
                files = {"source": (path.name, path.open("rb"))}
            result = _facebook_request(f"{page_id}/videos", token, data, files)
        else:
            result = _facebook_request(f"{page_id}/feed", token, {"message": text})
    finally:
        if files:
            for _, file_data in files.items():
                file_data[1].close()
    return str(result.get("post_id") or result.get("id") or "")


def _publish_instagram(text, media_filename, media_url):
    account_id = _env("INSTAGRAM_BUSINESS_ACCOUNT_ID")
    token = _env("INSTAGRAM_ACCESS_TOKEN") or _env("FACEBOOK_PAGE_ACCESS_TOKEN")
    if not account_id or not token:
        raise PublishError("Instagram post sozlamasi to'liq emas: INSTAGRAM_BUSINESS_ACCOUNT_ID va INSTAGRAM_ACCESS_TOKEN kerak.")
    kind = media_kind(media_filename, media_url)
    if not kind:
        raise PublishError("Instagram oddiy matn postini qabul qilmaydi. Rasm yoki MP4 video tanlang.")
    public_url = _public_media_url(media_filename, media_url)
    version = _env("FACEBOOK_GRAPH_API_VERSION", "v22.0").strip("/") or "v22.0"
    create_data = {"caption": _truncate(text, 2200), "access_token": token}
    if kind == "image":
        create_data["image_url"] = public_url
    else:
        create_data.update({"media_type": "REELS", "video_url": public_url, "share_to_feed": "true"})
    response = requests.post(f"https://graph.facebook.com/{version}/{account_id}/media", data=create_data, timeout=90)
    if not response.ok:
        _api_error(response, "Instagram")
    container_id = response.json().get("id")
    if not container_id:
        raise PublishError("Instagram: media konteyneri yaratilmagan.")

    # Meta video/reelni tayyorlashi uchun ozgina vaqt kerak bo'lishi mumkin.
    for _ in range(15):
        check = requests.get(
            f"https://graph.facebook.com/{version}/{container_id}",
            params={"fields": "status_code,status", "access_token": token}, timeout=30,
        )
        if not check.ok:
            _api_error(check, "Instagram")
        status = (check.json().get("status_code") or "FINISHED").upper()
        if status == "FINISHED":
            break
        if status in {"ERROR", "EXPIRED"}:
            raise PublishError("Instagram: media faylini tayyorlashda xato yuz berdi.")
        time.sleep(4)
    else:
        raise PublishError("Instagram video hali tayyor emas. Bir necha daqiqadan keyin qayta yuboring.")
    published = requests.post(
        f"https://graph.facebook.com/{version}/{account_id}/media_publish",
        data={"creation_id": container_id, "access_token": token}, timeout=90,
    )
    if not published.ok:
        _api_error(published, "Instagram")
    return str(published.json().get("id") or "")


def _publish(platform, job, target=""):
    text = (job["content"] or "").strip()
    media_filename = job["media_filename"] or ""
    media_url = job["media_url"] or ""
    if platform == "telegram":
        return _publish_telegram(text, media_filename, media_url, target)
    if platform == "facebook":
        return _publish_facebook(text, media_filename, media_url)
    if platform == "instagram":
        return _publish_instagram(text, media_filename, media_url)
    raise PublishError("Noma'lum post platformasi.")


def publish_job(job_id):
    """Bitta navbatdagi postni yuboradi va har platforma natijasini saqlaydi."""
    if not _publish_lock.acquire(blocking=False):
        return False, "Boshqa post hozir yuborilmoqda. Biroz kutib qayta urinib ko'ring."
    try:
        conn = _db()
        job = conn.execute("SELECT * FROM publish_jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            conn.close()
            return False, "Post navbatda topilmadi."
        all_deliveries = conn.execute("SELECT * FROM publish_deliveries WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        if not all_deliveries:
            conn.close()
            return False, "Post uchun platforma tanlanmagan."
        # Qisman muvaffaqiyatli yuborilgan post qayta bosilsa, avval yuborilgan
        # platformaga ikkinchi marta chiqib ketmasin.
        deliveries = [row for row in all_deliveries if row["status"] != "sent"]
        if not deliveries:
            conn.close()
            return True, "Post avval barcha tanlangan tarmoqlarga yuborilgan."
        conn.execute("UPDATE publish_jobs SET status='publishing', error='' WHERE id=?", (job_id,))
        conn.commit()
        successes, errors = 0, []
        for delivery in deliveries:
            try:
                remote_id = _publish(delivery["platform"], job, delivery["target"] or "")
                conn.execute(
                    "UPDATE publish_deliveries SET status='sent', remote_id=?, error='', delivered_at=? WHERE id=?",
                    (remote_id, datetime.now(timezone.utc).isoformat(), delivery["id"]),
                )
                successes += 1
            except (PublishError, requests.RequestException) as exc:
                message = str(exc)[:600]
                conn.execute(
                    "UPDATE publish_deliveries SET status='failed', error=?, delivered_at=? WHERE id=?",
                    (message, datetime.now(timezone.utc).isoformat(), delivery["id"]),
                )
                errors.append(message)
            except Exception:
                # Kutilmagan xato butun navbatni qotirib qo'ymasligi kerak.
                message = "Post yuborishda kutilmagan xato yuz berdi. Loglarni tekshiring."
                conn.execute(
                    "UPDATE publish_deliveries SET status='failed', error=?, delivered_at=? WHERE id=?",
                    (message, datetime.now(timezone.utc).isoformat(), delivery["id"]),
                )
                errors.append(message)
            conn.commit()
        sent_count = conn.execute("SELECT count(*) FROM publish_deliveries WHERE job_id=? AND status='sent'", (job_id,)).fetchone()[0]
        total_count = len(all_deliveries)
        status = "sent" if sent_count == total_count else ("partial" if sent_count else "failed")
        summary = "; ".join(errors[:2])
        conn.execute(
            "UPDATE publish_jobs SET status=?, error=?, executed_at=? WHERE id=?",
            (status, summary, datetime.now(timezone.utc).isoformat(), job_id),
        )
        conn.commit()
        conn.close()
        if successes:
            return True, f"Post {successes} ta tarmoqqa yuborildi." if not errors else f"Post {successes} ta tarmoqqa yuborildi, ayrim tarmoqlarda xato bor."
        return False, summary or "Post yuborilmadi."
    finally:
        _publish_lock.release()


def start_publisher_worker(interval_seconds=20):
    """Rejalashtirilgan postlarni alohida kichik navbatda yuboradi."""
    global _worker_started
    if _worker_started:
        return
    _worker_started = True

    def worker():
        while True:
            try:
                conn = _db()
                due = conn.execute(
                    "SELECT id FROM publish_jobs WHERE status='scheduled' AND scheduled_at<=? ORDER BY scheduled_at LIMIT 5",
                    (datetime.now(timezone.utc).isoformat(),),
                ).fetchall()
                conn.close()
                for row in due:
                    publish_job(row["id"])
            except Exception:
                # Worker xatosi monitoring yoki asosiy Flask serverini to'xtatmaydi.
                pass
            time.sleep(max(10, interval_seconds))

    threading.Thread(target=worker, daemon=True, name="ums-publisher-worker").start()
