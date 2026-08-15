"""O'z Telegram kanali postlarini boshqa o'z tarmoqlariga rejalashtirib yuborish."""

import asyncio
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from services.social_publisher import publish_job

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
PUBLISH_DIR = BASE_DIR / "instance" / "publisher_media"
MAX_MEDIA_BYTES = 45 * 1024 * 1024
UZ_TZ = timezone(timedelta(hours=5))
SCHEDULE_POST_MAX_AGE = timedelta(hours=3)
# Fixed UTC+5 offset is intentional: Uzbekistan does not use daylight saving time.


def normalize_channel(value):
    """@username yoki t.me/username ko'rinishini yagona @username ga aylantiradi."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if "t.me/" in raw or "telegram.me/" in raw:
        parsed = urlparse(raw if "://" in raw else "https://" + raw)
        parts = [part for part in parsed.path.split("/") if part]
        raw = parts[0] if parts else ""
    raw = raw.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", raw):
        return ""
    return "@" + raw


def normalize_schedule_times(value):
    """Masalan `10:15, 19:39` ni saqlashga yaroqli yagona ko'rinishga o'tkazadi."""
    raw_items = re.split(r"[,;\s]+", (value or "").strip())
    minutes = set()
    for item in raw_items:
        if not item:
            continue
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", item)
        if not match:
            return ""
        minutes.add(int(match.group(1)) * 60 + int(match.group(2)))
    if not minutes or len(minutes) > 8:
        return ""
    return ",".join(f"{item // 60:02d}:{item % 60:02d}" for item in sorted(minutes))


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def request_repost_now(rule_id):
    """Flask tugmasi schedulerga shu qoidani keyingi aylanishda olishni aytadi."""
    conn = _db()
    changed = conn.execute(
        "UPDATE repost_rules SET run_requested=1, last_status='Sinov navbatga qo\'yildi.' WHERE id=? AND enabled=1",
        (rule_id,),
    ).rowcount
    conn.commit()
    conn.close()
    return bool(changed)


def _due(rule, current):
    if not rule["last_checked_at"]:
        return True
    try:
        previous = datetime.fromisoformat(rule["last_checked_at"].replace("Z", "+00:00"))
        previous = previous if previous.tzinfo else previous.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return current - previous >= timedelta(hours=max(1, int(rule["interval_hours"] or 12)))


def due_scheduled_slot(rule, current):
    """Hozir bajarilishi lozim bo'lgan UTC+5 jadval slotini qaytaradi."""
    schedule = normalize_schedule_times(rule["schedule_times"] or "")
    if not schedule:
        return ""
    local_now = current.astimezone(UZ_TZ)
    minute_now = local_now.hour * 60 + local_now.minute
    for time_text in schedule.split(","):
        hour, minute = (int(part) for part in time_text.split(":"))
        scheduled_minute = hour * 60 + minute
        # Listener har daqiqada ishlaydi. Server bir oz kech ishga tushsa ham,
        # besh daqiqalik oynada reja o'tkazib yuborilmaydi.
        if scheduled_minute <= minute_now < scheduled_minute + 5:
            slot = f"{local_now.date().isoformat()} {time_text}"
            if rule["last_schedule_slot"] != slot:
                return slot
    return ""


async def _latest_post(client, channel, max_post_age=None, require_media_text=False):
    """Eng yangi, yuborishga yaroqli postni topadi.

    Jadval rejimida matnsiz media yoki mediasiz matn barcha uch tarmoqda bir
    xil ko'rinmasligi sababli rasm/video + caption talab qilinadi.
    """
    entity = await client.get_entity(channel)
    messages = await client.get_messages(entity, limit=30 if max_post_age else 5)
    if not messages:
        return entity, None
    current = datetime.now(timezone.utc)
    for message in messages:
        message_time = getattr(message, "date", None)
        if message_time:
            message_time = message_time if message_time.tzinfo else message_time.replace(tzinfo=timezone.utc)
            if max_post_age and current - message_time > max_post_age:
                break
        text = (getattr(message, "text", None) or "").strip()
        has_media = bool(getattr(message, "photo", None) or getattr(message, "video", None))
        if require_media_text:
            if has_media and text:
                return entity, message
        elif text or has_media:
            return entity, message
    return entity, None


async def _save_media(client, message, rule_id):
    if not message.media or not (getattr(message, "photo", None) or getattr(message, "video", None)):
        return "", ""
    size = getattr(getattr(message, "file", None), "size", 0) or 0
    if size > MAX_MEDIA_BYTES:
        raise RuntimeError("Rasm/video 45 MB dan katta. Telegram bot orqali yuborish uchun kichikroq fayl kerak.")
    PUBLISH_DIR.mkdir(parents=True, exist_ok=True)
    # Telethon fayl kengaytmasini saqlab, ismni o'zi belgilaydi.
    stored = await client.download_media(message, file=str(PUBLISH_DIR / f"repost_{rule_id}_{message.id}"))
    if not stored:
        raise RuntimeError("Telegram postidagi media yuklab olinmadi.")
    return Path(stored).name, ""


def _new_publish_job(conn, rule, message, media_filename):
    created_at = datetime.now(timezone.utc).isoformat()
    content = (message.text or "").strip()
    cursor = conn.execute(
        "INSERT INTO publish_jobs(content,media_filename,media_url,status,created_at) VALUES(?,?,?,?,?)",
        (content, media_filename, "", "queued", created_at),
    )
    job_id = cursor.lastrowid
    deliveries = []
    if rule["telegram_target"]:
        deliveries.append((job_id, "telegram", rule["telegram_target"], "queued"))
    if rule["facebook_enabled"]:
        deliveries.append((job_id, "facebook", "", "queued"))
    if rule["instagram_enabled"]:
        deliveries.append((job_id, "instagram", "", "queued"))
    conn.executemany(
        "INSERT INTO publish_deliveries(job_id,platform,target,status) VALUES(?,?,?,?)",
        deliveries,
    )
    return job_id


async def _process_rule(client, rule, max_post_age=None):
    current = datetime.now(timezone.utc)
    conn = _db()
    try:
        # Bir xil kanal postini qayta-qayta joylamaymiz. Agar avvalgi postda
        # bir tarmoq xato bergan bo'lsa, faqat xato bo'lgan target qayta urinadi.
        entity, message = await _latest_post(
            client,
            rule["source_channel"],
            max_post_age=max_post_age,
            require_media_text=bool(max_post_age),
        )
        if not message:
            message_status = "So'nggi 3 soatda rasm/video va matni bor yangi post topilmadi." if max_post_age else "Kanalda yuborishga mos post topilmadi."
            conn.execute("UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?", (current.isoformat(), message_status, rule["id"]))
            conn.commit()
            return
        if rule["last_source_message_id"] == message.id and rule["last_job_id"]:
            job_id = rule["last_job_id"]
        elif rule["last_source_message_id"] == message.id:
            conn.execute("UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?", (current.isoformat(), "Yangi post yo'q.", rule["id"]))
            conn.commit()
            return
        else:
            media_filename, _ = await _save_media(client, message, rule["id"])
            if not (message.text or "").strip() and not media_filename:
                conn.execute("UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?", (current.isoformat(), "Oxirgi post rasm/video yoki matn emas.", rule["id"]))
                conn.commit()
                return
            job_id = _new_publish_job(conn, rule, message, media_filename)
            conn.execute(
                "UPDATE repost_rules SET last_source_message_id=?, last_job_id=?, last_checked_at=?, last_status=? WHERE id=?",
                (message.id, job_id, current.isoformat(), "Yangi post yuborilmoqda…", rule["id"]),
            )
            conn.commit()

        ok, response = await asyncio.to_thread(publish_job, job_id)
        job = conn.execute("SELECT status FROM publish_jobs WHERE id=?", (job_id,)).fetchone()
        status = (job["status"] if job else "failed")
        conn.execute(
            "UPDATE repost_rules SET last_checked_at=?, last_reposted_at=?, last_status=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat() if ok else rule["last_reposted_at"], response[:500], rule["id"]),
        )
        conn.commit()
    except Exception as exc:
        conn.execute(
            "UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), f"Xato: {str(exc)[:430]}", rule["id"]),
        )
        conn.commit()
    finally:
        conn.close()


async def process_repost_event(client, username, message):
    """Yangi Telegram posti kelishi bilan realtime qoidalarni darhol bajaradi."""
    source = "@" + (username or "").lower()
    if not username:
        return
    conn = _db()
    rules = conn.execute(
        "SELECT * FROM repost_rules WHERE enabled=1 AND mode='realtime' AND lower(source_channel)=? ORDER BY id",
        (source,),
    ).fetchall()
    conn.close()
    for rule in rules:
        # Yangi eventda aynan yangi post bo'ladi. Oldingi ID qaytib qolgan bo'lsa
        # dublikat yuborilmasin.
        if rule["last_source_message_id"] == message.id:
            continue
        current = datetime.now(timezone.utc)
        conn = _db()
        try:
            media_filename, _ = await _save_media(client, message, rule["id"])
            if not (message.text or "").strip() and not media_filename:
                conn.execute(
                    "UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?",
                    (current.isoformat(), "Yangi post rasm/video yoki matn emas.", rule["id"]),
                )
                conn.commit()
                continue
            job_id = _new_publish_job(conn, rule, message, media_filename)
            conn.execute(
                "UPDATE repost_rules SET last_source_message_id=?, last_job_id=?, last_checked_at=?, last_status=? WHERE id=?",
                (message.id, job_id, current.isoformat(), "Yangi post darhol yuborilmoqda…", rule["id"]),
            )
            conn.commit()
            ok, response = await asyncio.to_thread(publish_job, job_id)
            conn.execute(
                "UPDATE repost_rules SET last_checked_at=?, last_reposted_at=?, last_status=? WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat() if ok else rule["last_reposted_at"], response[:500], rule["id"]),
            )
            conn.commit()
        except Exception as exc:
            conn.execute(
                "UPDATE repost_rules SET last_checked_at=?, last_status=? WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), f"Xato: {str(exc)[:430]}", rule["id"]),
            )
            conn.commit()
        finally:
            conn.close()


async def process_due_reposts(client):
    """Telegram listener ichidagi bitta clientdan foydalanib, due qoidalarni bajaradi."""
    conn = _db()
    rules = conn.execute("SELECT * FROM repost_rules WHERE enabled=1 ORDER BY id").fetchall()
    conn.close()
    current = datetime.now(timezone.utc)
    for rule in rules:
        if rule["run_requested"]:
            request_db = _db()
            try:
                request_db.execute("UPDATE repost_rules SET run_requested=0 WHERE id=?", (rule["id"],))
                request_db.commit()
            finally:
                request_db.close()
            await _process_rule(client, rule, SCHEDULE_POST_MAX_AGE if rule["mode"] == "schedule" else None)
            continue
        # realtime qoida post kelishi bilan ishlaydi; last_checked_at NULL bo'lsa
        # yangi qoida uchun boshlang'ich eng so'nggi post bir marta olinadi.
        if rule["mode"] == "realtime":
            if not rule["last_checked_at"]:
                await _process_rule(client, rule)
        elif rule["mode"] == "schedule":
            slot = due_scheduled_slot(rule, current)
            if slot:
                # Shu vaqt oralig'ida bir necha marta yuborilib ketmasin.
                slot_db = _db()
                try:
                    slot_db.execute("UPDATE repost_rules SET last_schedule_slot=? WHERE id=?", (slot, rule["id"]))
                    slot_db.commit()
                finally:
                    slot_db.close()
                await _process_rule(client, rule, SCHEDULE_POST_MAX_AGE)
        elif _due(rule, current):
            await _process_rule(client, rule)
