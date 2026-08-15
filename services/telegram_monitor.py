import asyncio
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from services.media_ai import enqueue_media
from services.telegram_notifier import remove_post_notifications, send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
SESSION_PATH = BASE_DIR / "instance" / "telegram_session"
MEDIA_DIR = BASE_DIR / "instance" / "media"
state = {
    "running": False,
    "listening": False,
    "last_message": "Hali skanerlash bajarilmagan.",
    "found": 0,
    "started_at": datetime.now(timezone.utc),
}
_lock = threading.Lock()
_listener_lock = threading.Lock()
_poll_offset = 0


def _config():
    load_dotenv(BASE_DIR / ".env")
    api_id, api_hash = os.getenv("TELEGRAM_API_ID"), os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("TELEGRAM_API_ID va TELEGRAM_API_HASH .env faylida to‘ldirilmagan.")
    return int(api_id), api_hash


async def _scan(days=30):
    from telethon import TelegramClient
    api_id, api_hash = _config()
    conn = sqlite3.connect(DB_PATH, timeout=30); conn.row_factory = sqlite3.Row; conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute("SELECT * FROM sources WHERE platform='telegram' AND enabled=1").fetchall()
    keywords = [r["value"].lower().strip() for r in conn.execute("SELECT value FROM keywords").fetchall()]
    if not sources: conn.close(); return 0, "Telegram manbasi qo‘shilmagan."
    if not keywords: conn.close(); return 0, "Kalit so‘z qo‘shilmagan."
    since, found = datetime.now(timezone.utc) - timedelta(days=days), 0
    async with TelegramClient(str(SESSION_PATH), api_id, api_hash) as client:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram sessiyasi yo‘q. Avval: python telegram_login.py buyrug‘ini bajaring.")
        for source in sources:
            try:
                entity = await client.get_entity(source["name"])
                username = getattr(entity, "username", None)
                async for msg in client.iter_messages(entity, limit=500 if days == 1 else 1500):
                    if msg.date < since: break
                    text = msg.text or ""
                    for keyword in [k for k in keywords if k in text.lower()]:
                        url = f"https://telegram.me/{username}/{msg.id}" if username else None
                        if url and conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone(): continue
                        conn.execute("INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)", ("telegram", "@" + username if username else source["name"], keyword, text.replace("\n", " ").strip()[:120], text, url, "neutral", msg.date.astimezone(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
                        found += 1
                conn.commit()
            except Exception as exc: print(f"Telegram kanal xatosi ({source['name']}): {exc}")
    conn.close()
    return found, f"Skanerlash tugadi: {found} ta mos post topildi."


def _worker(days):
    try: state["found"], state["last_message"] = asyncio.run(_scan(days))
    except Exception as exc: state["last_message"] = f"Xato: {exc}"
    finally: state["running"] = False; _lock.release()


def start_scan(days=30):
    # Katta kanal ro'yxati uchun tarixni qayta o'qish kerak emas: faqat
    # Telethon NewMessage eventlari orqali yangi postlar olinadi.
    return False, "Telegram tarixiy skaneri o‘chirilgan. Faqat yangi postlar real vaqtda kuzatiladi."


def _save_live_message(conn, source_name, entity, msg, keywords):
    text = msg.text or ""
    if not text:
        return 0
    username = getattr(entity, "username", None)
    url = f"https://telegram.me/{username}/{msg.id}" if username else None
    added = 0
    for keyword in [k for k in keywords if k in text.lower()]:
        if url and conn.execute("SELECT id FROM results WHERE url=?", (url,)).fetchone():
            continue
        conn.execute("INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)", ("telegram", "@" + username if username else source_name, keyword, text.replace("\n", " ").strip()[:120], text, url, "neutral", msg.date.astimezone(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
        added += 1
    conn.commit()
    return added


def _channel_key(value):
    """@kanal va t.me/kanal yozuvlarini bitta taqqoslanadigan ko'rinishga keltiradi."""
    value = str(value or "").strip().lower()
    if not value:
        return ""
    value = value.replace("https://", "").replace("http://", "").split("?", 1)[0].rstrip("/")
    for host in ("t.me/", "www.t.me/", "telegram.me/", "www.telegram.me/"):
        if value.startswith(host):
            value = value[len(host):]
            break
    return value.lstrip("@").split("/", 1)[0]


def _source_is_enabled(sources, username):
    channel = _channel_key(username)
    if not channel:
        return False
    return any(
        channel in {_channel_key(source["name"]), _channel_key(source["url"])}
        for source in sources
    )


def _public_poll_settings():
    """Ochiq kanallarni a'zo bo'lmasdan tekshirish tezligi.

    Bir vaqtning o'zida ozgina kanal so'raladi. Bu Telegram FloodWait xavfini
    kamaytiradi va katta ro'yxatda ham boshqa qismlarni to'xtatmaydi.
    """
    load_dotenv(BASE_DIR / ".env")
    try:
        interval = max(int(os.getenv("TELEGRAM_PUBLIC_POLL_SECONDS", "60")), 30)
        batch_size = max(min(int(os.getenv("TELEGRAM_PUBLIC_POLL_BATCH", "8")), 20), 1)
    except ValueError:
        interval, batch_size = 60, 8
    return interval, batch_size


def _public_target(source):
    """Public Telegram kanalini Telethon o'qiydigan ko'rinishga qaytaradi."""
    for value in (source["url"], source["name"]):
        value = str(value or "").strip()
        if value:
            return value
    return ""


def _upsert_cursor(conn, source_id, message_id):
    timestamp = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO telegram_source_cursors(source_id,last_message_id,initialized_at,checked_at)
        VALUES(?,?,?,?)
        ON CONFLICT(source_id) DO UPDATE SET last_message_id=excluded.last_message_id, checked_at=excluded.checked_at
        """,
        (source_id, int(message_id), timestamp, timestamp),
    )


async def _poll_one_public_source(client, source):
    """Bitta public kanalning faqat kursoridan keyingi postlarini o'qiydi."""
    target = _public_target(source)
    if not target:
        return 0
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        entity = await client.get_entity(target)
        latest_items = await client.get_messages(entity, limit=1)
        if not latest_items:
            return 0
        latest = latest_items[0]
        cursor = conn.execute(
            "SELECT last_message_id FROM telegram_source_cursors WHERE source_id=?",
            (source["id"],),
        ).fetchone()
        # Birinchi ko'rishda eng oxirgi postga kursor qo'yamiz. Shu tariqa eski
        # xabarlar hech qachon dashboardga tushmaydi.
        if not cursor:
            # Dastur yoki manba qo'shilishidan avvalgi tarix ataylab olinmaydi.
            since = state["started_at"]
            try:
                created = datetime.fromisoformat((source["created_at"] or "").replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                since = max(since, created)
            except (TypeError, ValueError):
                pass
            messages = []
            async for message in client.iter_messages(entity, limit=100):
                if message.date.astimezone(timezone.utc) <= since:
                    break
                messages.append(message)
            found = 0
            for message in reversed(messages):
                added, queued = await _process_monitored_message(client, entity, message)
                found += added
            _upsert_cursor(conn, source["id"], latest.id)
            conn.commit()
            return found
        last_id = int(cursor["last_message_id"])
        if latest.id <= last_id:
            _upsert_cursor(conn, source["id"], last_id)
            conn.commit()
            return 0
        messages = []
        async for message in client.iter_messages(entity, min_id=last_id, limit=100):
            messages.append(message)
        found = 0
        for message in reversed(messages):
            added, queued = await _process_monitored_message(client, entity, message)
            found += added
        _upsert_cursor(conn, source["id"], latest.id)
        conn.commit()
        return found
    finally:
        conn.close()


async def _poll_public_sources_once(client):
    global _poll_offset
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        sources = conn.execute(
            "SELECT id,name,url,created_at FROM sources WHERE platform='telegram' AND enabled=1 ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    public_sources = [source for source in sources if _channel_key(_public_target(source))]
    if not public_sources:
        return 0, 0
    _interval, batch_size = _public_poll_settings()
    start = _poll_offset % len(public_sources)
    batch = [public_sources[(start + index) % len(public_sources)] for index in range(min(batch_size, len(public_sources)))]
    _poll_offset = (start + len(batch)) % len(public_sources)
    checked, found = 0, 0
    for source in batch:
        try:
            found += await _poll_one_public_source(client, source)
            checked += 1
        except Exception as exc:
            print(f"Telegram public kanal tekshiruvi xatosi ({source['name']}): {type(exc).__name__}: {exc}")
    return checked, found


async def _public_poll_loop(client):
    """Katta public kanal ro'yxatini kichik qismlarda doimiy aylantiradi."""
    while True:
        try:
            checked, found = await _poll_public_sources_once(client)
            if found:
                state["last_message"] = f"Telegramdagi {found} ta yangi mos post topildi."
            elif checked and not state["last_message"].startswith("Telegram real-time xato"):
                state["last_message"] = f"Telegramdagi ochiq manbalar tekshirilmoqda ({checked} ta navbat)."
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Telegram public monitoring xatosi: {type(exc).__name__}: {exc}")
        interval, _batch_size = _public_poll_settings()
        await asyncio.sleep(interval)


async def _process_monitored_message(client, chat, msg):
    """Bitta yangi postni event yoki qisqa qayta-ulanish tekshiruvidan qabul qiladi."""
    username = getattr(chat, "username", None)
    if not username:
        return 0, False
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute(
        "SELECT id,name,url FROM sources WHERE platform='telegram' AND enabled=1"
    ).fetchall()
    source = next(
        (
            item for item in sources
            if _channel_key(username) in {_channel_key(item["name"]), _channel_key(item["url"])}
        ),
        None,
    )
    if not source:
        conn.close()
        return 0, False
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    added = _save_live_message(conn, "@" + username, chat, msg, keywords)
    _upsert_cursor(conn, source["id"], msg.id)
    conn.commit()
    conn.close()

    queued = False
    if not added and msg.media:
        queued = await _queue_live_media(client, "@" + username, chat, msg)
        if queued:
            state["last_message"] = "Yangi rasm/video AI tahliliga yuborildi."
    if added:
        state.update(found=state["found"] + added, last_message=f"Yangi post topildi: {added} ta kalit so‘z mos keldi.")
        post_url = f"https://telegram.me/{username}/{msg.id}"
        send_notification("Telegram", "@" + username, "Kalit so‘z mos keldi", msg.text or "Yangi Telegram posti", post_url)
    return added, queued


async def _catch_up_after_connect(client, since):
    """Dastur ishlayotgan paytdagi, ammo qisqa uzilishda kelgan postlarni ushlab oladi.

    `since` ishga tushish/yakuniy ulanish vaqtidir; undan oldingi tarix ataylab
    o'qilmaydi. URL bo'yicha dublikatdan himoya mavjud.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    sources = conn.execute(
        "SELECT id, name, url FROM sources WHERE platform='telegram' AND enabled=1"
    ).fetchall()
    cursor_source_ids = {
        row[0] for row in conn.execute("SELECT source_id FROM telegram_source_cursors").fetchall()
    }
    conn.close()
    processed = 0
    for source in sources:
        # Yangi ulanayotgan kanal uchun eski tarixni o'qimaymiz. Uni public
        # poller birinchi aylanishida eng oxirgi postga belgilab oladi.
        if source["id"] not in cursor_source_ids:
            continue
        target = source["name"] or source["url"]
        if not target:
            continue
        try:
            entity = await client.get_entity(target)
            messages = []
            # Bu tarixiy skaner emas: faqat ulanish oralig'idagi bir necha post.
            async for msg in client.iter_messages(entity, limit=25):
                published = msg.date.astimezone(timezone.utc)
                if published <= since:
                    break
                messages.append(msg)
            for msg in reversed(messages):
                added, queued = await _process_monitored_message(client, entity, msg)
                processed += int(bool(added or queued))
        except Exception as exc:
            print(f"Telegram qayta-ulanish tekshiruvi xatosi ({target}): {exc}")
    return processed


async def _queue_live_media(client, source_name, entity, msg):
    """Kalit so‘zsiz kelgan rasm/video/audio postni lokal AI navbatiga yuboradi."""
    if not msg.media:
        return False
    size = getattr(getattr(msg, "file", None), "size", 0) or 0
    if size > 80 * 1024 * 1024:
        print(f"Katta media o‘tkazib yuborildi ({source_name}): {size} bayt")
        return False
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    file_path = await client.download_media(msg, file=str(MEDIA_DIR))
    if not file_path:
        return False
    username = getattr(entity, "username", None)
    url = f"https://telegram.me/{username}/{msg.id}" if username else None
    mime_type = str(getattr(getattr(msg, "file", None), "mime_type", "") or "").lower()
    if getattr(msg, "video", None) or mime_type.startswith("video/"):
        media_type = "video"
    elif getattr(msg, "audio", None) or getattr(msg, "voice", None) or mime_type.startswith("audio/"):
        media_type = "audio"
    else:
        media_type = "image"
    job_id = enqueue_media(
        file_path,
        media_type,
        "@" + username if username else source_name,
        url,
        msg.date.astimezone(timezone.utc).isoformat(),
    )
    print(f"Telegram {media_type} AI navbatiga qo'shildi: {source_name}, job={job_id}")
    return True


def _remove_deleted_posts(username, message_ids):
    """Telegramdan o'chirilgan post dashboard va AI navbatida qolmasin."""
    if not username or not message_ids:
        return 0
    urls = []
    for message_id in message_ids:
        urls.extend((
            f"https://telegram.me/{username}/{message_id}",
            f"https://t.me/{username}/{message_id}",
        ))
    placeholders = ",".join("?" for _ in urls)
    # Dashboarddan oldin botdagi xabarlar ham o'chirilsin.
    remove_post_notifications(urls)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    deleted = conn.execute(
        f"DELETE FROM results WHERE platform='telegram' AND url IN ({placeholders})", urls
    ).rowcount
    # Hali AI kutayotgan media ham keyin natijaga aylanib qolmasin.
    conn.execute(
        f"DELETE FROM media_jobs WHERE url IN ({placeholders})",
        urls,
    )
    conn.commit()
    conn.close()
    return deleted


async def _listen(catchup_since):
    from telethon import TelegramClient, events
    api_id, api_hash = _config()
    async with TelegramClient(str(SESSION_PATH), api_id, api_hash) as client:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram sessiyasi yo‘q. Avval telegram_login.py ni ishga tushiring.")

        @client.on(events.NewMessage)
        async def on_new_message(event):
            try:
                chat = await event.get_chat()
                username = getattr(chat, "username", None)
                if not username:
                    return
                await _process_monitored_message(client, chat, event.message)
            except Exception as exc:
                print(f"Yangi Telegram posti xatosi: {exc}")

        @client.on(events.MessageDeleted)
        async def on_deleted_message(event):
            try:
                chat = await event.get_chat()
                username = getattr(chat, "username", None)
                if not username:
                    return
                deleted = _remove_deleted_posts(username, event.deleted_ids)
                if deleted:
                    state["last_message"] = f"Telegramdan o‘chirilgan {deleted} ta post natijalardan olib tashlandi."
            except Exception as exc:
                print(f"Telegram o‘chirilgan post xatosi: {exc}")

        state.update(listening=True, last_message="Yangi Telegram postlari real vaqtda kuzatilmoqda.")
        caught = await _catch_up_after_connect(client, catchup_since)
        checkpoint = datetime.now(timezone.utc)
        if caught:
            state["last_message"] = f"Ulanish paytida qolgan {caught} ta yangi post tekshirildi."
        # A'zo bo'lmagan public kanallar ham navbat bilan tekshiriladi. Ular
        # uchun Telegram update yubormaydi, shu sababli alohida xavfsiz poller
        # kerak bo'ladi.
        poller = asyncio.create_task(_public_poll_loop(client))
        try:
            await client.run_until_disconnected()
        finally:
            poller.cancel()
            try:
                await poller
            except asyncio.CancelledError:
                pass
        return checkpoint


def _listener_worker(started_at):
    """Ulanish uzilsa monitoringni o'zi qayta tiklaydi."""
    checkpoint = started_at
    retry_delay = 5
    try:
        while True:
            try:
                checkpoint = asyncio.run(_listen(checkpoint)) or checkpoint
                state.update(listening=False, last_message="Telegram ulanishi uzildi; qayta ulanmoqda.")
            except Exception as exc:
                state.update(listening=False, last_message=f"Telegram real-time xato: {exc}")
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
    finally:
        _listener_lock.release()


def start_realtime_listener():
    if not _listener_lock.acquire(blocking=False):
        return
    started_at = datetime.now(timezone.utc)
    state.update(listening=False, last_message="Telegram real-time monitoring ulanmoqda.")
    threading.Thread(target=_listener_worker, args=(started_at,), daemon=True).start()
