import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from services.devsms_notifier import send_sms_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
_started = False
_process_lock = None
state = {"listening": False, "last_message": "Bot hali ishga tushmagan."}
_title_translation_cache = {}


def _uz_time(value=None):
    """UTC vaqtini Toshkent (UTC+5) vaqtiga o'tkazadi."""
    try:
        if value:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        else:
            moment = datetime.now(timezone.utc)
        return moment.astimezone(timezone(timedelta(hours=5))).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return datetime.now(timezone(timedelta(hours=5))).strftime("%Y-%m-%d %H:%M")


def _topic_from_title(title):
    """Google News sarlavhasidan sayt nomisiz qisqa asosiy mavzuni oladi."""
    topic = " ".join((title or "").replace("\n", " ").split())
    # Google News ko'pincha "Mavzu - Sayt nomi" ko'rinishida keladi.
    for separator in (" — ", " | ", " - "):
        if separator in topic:
            before, after = topic.rsplit(separator, 1)
            if before and 1 <= len(after) <= 60:
                topic = before.strip()
                break
    return topic[:220] or "Yangi xabar"


def _uzbek_title(title, platform=""):
    """Google News sarlavhalarini bot uchun o'zbekchaga o'giradi.

    Gemini limiti yoki tarmoq xatosi bo'lsa monitoring to'xtamasligi uchun
    original sarlavha qaytariladi.
    """
    original = " ".join((title or "").split())
    if not original or (platform or "").lower() != "google":
        return original
    if original in _title_translation_cache:
        return _title_translation_cache[original]
    # Tarjima uchun lokal Ollama ishlatiladi: Gemini quota/model xatosi bot
    # bildirishnomasini kutib qo'ymasligi kerak.
    try:
        load_dotenv(BASE_DIR / ".env")
        model = os.getenv("OLLAMA_TEXT_MODEL", os.getenv("OLLAMA_VISION_MODEL", "llava:7b"))
        response = requests.post(
            "http://127.0.0.1:11434/api/generate",
            json={
                "model": model,
                "prompt": (
                    "Quyidagi yangilik sarlavhasini faqat tabiiy o'zbek tiliga "
                    "tarjima qil. Bitta satr yoz. Izoh, tahlil, emoji yoki 'tarjima' "
                    "so'zini qo'shma.\n\nSarlavha: " + original
                ),
                "stream": False,
                "options": {"temperature": 0.1, "num_predict": 110},
            },
            timeout=12,
        )
        response.raise_for_status()
        translated = " ".join(str(response.json().get("response", "")).strip().split())
        for prefix in ("sarlavha:", "tarjima:", "o'zbekcha:", "o‘zbekcha:"):
            if translated.lower().startswith(prefix):
                translated = translated[len(prefix):].strip()
        if translated:
            _title_translation_cache[original] = translated
            return translated
    except Exception:
        # Bir xil xato uchun har bir xabarda qayta kutib qolmasin.
        _title_translation_cache[original] = original
    return original


def _settings():
    load_dotenv(BASE_DIR / ".env")
    return os.getenv("TELEGRAM_NOTIFY_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_NOTIFY_CHAT_ID", "").strip()


def _menu_markup():
    """Bot chatida doim ko'rinadigan asosiy boshqaruv tugmalari."""
    return {
        "keyboard": [
            [{"text": "📊 Holat"}, {"text": "📅 Bugungi topilmalar"}],
            [{"text": "🕒 So'nggi topilmalar"}, {"text": "❓ Yordam"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def _send(token, chat_id, text, url="", show_menu=False, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if show_menu:
        payload["reply_markup"] = _menu_markup()
    elif url and url.startswith("http"):
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "🔗 Postni ochish", "url": url}]]}
    response = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=25)
    data = response.json()
    return data if response.ok and data.get("ok") else None


def _remember_message(result_url, chat_id, message_id):
    if not result_url or not message_id:
        return
    conn = sqlite3.connect(DB_PATH, timeout=20)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO bot_messages(result_url,chat_id,message_id,created_at) VALUES(?,?,?,?)",
            (result_url, str(chat_id), int(message_id), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _telegram_url_variants(urls):
    """t.me va telegram.me bir postning ikki xil yozilishini birlashtiradi."""
    variants = set()
    for url in urls:
        if not url:
            continue
        variants.add(url)
        parsed = urlparse(url)
        if parsed.netloc.lower() in ("t.me", "telegram.me"):
            path = parsed.path.rstrip("/")
            variants.update({f"https://t.me{path}", f"https://telegram.me{path}"})
    return list(variants)


def remove_post_notifications(urls):
    """Telegramdagi original post o'chirilganda botdagi mos xabarlarni ham o'chiradi."""
    urls = _telegram_url_variants(urls)
    if not urls:
        return 0
    token, configured_chat = _settings()
    if not token or not configured_chat:
        return 0
    placeholders = ",".join("?" for _ in urls)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT id,chat_id,message_id FROM bot_messages WHERE result_url IN ({placeholders})", urls
        ).fetchall()
        removed_ids = []
        for row in rows:
            try:
                response = requests.post(
                    f"https://api.telegram.org/bot{token}/deleteMessage",
                    json={"chat_id": row["chat_id"], "message_id": row["message_id"]},
                    timeout=15,
                )
                # Telegram xabar oldin o'chgan bo'lsa ham bazadagi bog'lanish qolmasin.
                if response.ok or response.status_code == 400:
                    removed_ids.append(row["id"])
            except requests.RequestException:
                continue
        if removed_ids:
            conn.executemany("DELETE FROM bot_messages WHERE id=?", [(item,) for item in removed_ids])
            conn.commit()
        return len(removed_ids)
    finally:
        conn.close()


def send_notification(platform, source, keyword, title, url=""):
    """UMS topilmasini Telegram va ixtiyoriy DevSMS orqali yuboradi."""
    token, chat_id = _settings()
    topic = _uzbek_title(_topic_from_title(title), platform)[:350] or "Yangi xabar"
    text = (
        "🔴 UMS: yangi topilma\n"
        f"Platforma: {platform}\n"
        f"Manba: {source}\n"
        f"Kalit so‘z: {keyword or 'AI tahlil'}\n"
        f"Mavzu: {topic}\n"
        f"Vaqt (UTC+5): {_uz_time()}"
    )
    if url and url.startswith("http"):
        text += f"\n🔗 {url}"
    telegram_ok = False
    telegram_message = "Bot token yoki Chat ID kiritilmagan."
    if token and chat_id:
        try:
            delivery = _send(token, chat_id, text, url)
            if delivery:
                telegram_ok = True
                telegram_message = "Telegram botga yuborildi."
                if url and "telegram.me/" in url:
                    _remember_message(url, chat_id, delivery.get("result", {}).get("message_id"))
            else:
                telegram_message = "Telegram bot xabarni qabul qilmadi. Chat ID va botga /start berilganini tekshiring."
        except requests.RequestException:
            telegram_message = "Telegram botiga ulanishda tarmoq xatosi yuz berdi."

    sms_text = f"UMS yangi topilma\n{platform} | {source}\nKalit: {keyword or 'AI tahlil'}\n{topic}\nVaqt: {_uz_time()}"
    if url and url.startswith("http"):
        sms_text += f"\n{url}"
    sms_ok, sms_message = send_sms_notification(sms_text)
    if telegram_ok or sms_ok:
        return True, telegram_message if telegram_ok else sms_message
    return False, telegram_message if "kiritilmagan" not in telegram_message else sms_message


def _command_text(command):
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        if command in ("/start", "/help"):
            return (
                "<b>🤖 UMS monitoring boti</b>\n"
                "<i>Yangi topilmalar shu yerga keladi.</i>\n\n"
                "📊 Holat — tizim va AI navbati\n"
                "📅 Bugungi topilmalar — bugun topilganlar\n"
                "🕒 So'nggi topilmalar — oxirgi 5 ta xabar\n"
                "❓ Yordam — ushbu oynani qayta ochish"
            ), ""
        if command == "/status":
            today = datetime.now(timezone(timedelta(hours=5))).date().isoformat()
            sources = conn.execute("SELECT count(*) FROM sources WHERE enabled=1").fetchone()[0]
            queued = conn.execute("SELECT count(*) FROM media_jobs WHERE status IN ('queued','processing','waiting')").fetchone()[0]
            today_count = conn.execute("SELECT count(*) FROM results WHERE date(datetime(published_at, '+5 hours'))=?", (today,)).fetchone()[0]
            return f"<b>📊 UMS holati</b>\n\n✅ <b>Faol manbalar:</b> {sources}\n📬 <b>Bugungi topilmalar:</b> {today_count}\n🤖 <b>AI navbati:</b> {queued}", ""
        if command == "/today":
            today = datetime.now(timezone(timedelta(hours=5))).date().isoformat()
            rows = conn.execute("SELECT platform,source_name,keyword,title,url,published_at FROM results WHERE date(datetime(published_at, '+5 hours'))=? ORDER BY published_at DESC LIMIT 5", (today,)).fetchall()
            heading = "<b>📅 Bugungi topilmalar</b>\n<i>Eng so'nggi 5 ta mos xabar</i>"
        elif command == "/latest":
            rows = conn.execute("SELECT platform,source_name,keyword,title,url,published_at FROM results ORDER BY published_at DESC LIMIT 5").fetchall()
            heading = "<b>🕒 So'nggi topilmalar</b>\n<i>Eng so'nggi 5 ta mos xabar</i>"
        else:
            return "<b>Buyruq topilmadi.</b> Pastdagi menyudan tanlang.", ""
        if not rows:
            return heading + "\n\n<i>Hali mos topilma yo‘q.</i>", ""
        lines = [heading]
        for index, row in enumerate(rows, 1):
            # Bot tugmasi javobi tez chiqishi kerak. Tarjima faqat yangi
            # bildirishnoma kelayotgan paytda bajariladi; shu yerda esa oldin
            # tarjima qilingan sarlavha bo'lsa undan foydalanamiz.
            raw_title = row["title"] or "Xabar"
            title_text = _title_translation_cache.get(" ".join(raw_title.split()), raw_title)
            title = escape(title_text[:115])
            source = escape(row["source_name"] or "Manba")
            platform = escape((row["platform"] or "manba").upper())
            keyword = escape(row["keyword"] or "AI tahlil")
            open_link = ""
            if (row["url"] or "").startswith("http"):
                open_link = f'\n<a href="{escape(row["url"], quote=True)}">🔗 Postni ochish</a>'
            published = escape(_uz_time(row["published_at"]))
            lines.append(f"\n<b>{index}. {platform}</b> · {source}\n🔎 <code>{keyword}</code>\n{title}\n🕒 <i>{published} (UTC+5)</i>{open_link}")
        first_url = rows[0]["url"] or ""
        return "\n\n".join(lines), first_url
    finally:
        conn.close()


def _normalize_command(raw_text):
    """Pastdagi Telegram tugmalarini amaldagi bot buyruqlariga aylantiradi."""
    raw = (raw_text or "").strip()
    buttons = {
        "holat": "/status",
        "📊 holat": "/status",
        "bugungi topilmalar": "/today",
        "📅 bugungi topilmalar": "/today",
        "songgi topilmalar": "/latest",
        "so'nggi topilmalar": "/latest",
        "🕒 so'nggi topilmalar": "/latest",
        "yordam": "/help",
        "❓ yordam": "/help",
    }
    return buttons.get(raw.lower(), raw.split()[0].lower().split("@")[0] if raw else "")


def _command_worker():
    token, allowed_chat = _settings()
    if not token or not allowed_chat:
        state["last_message"] = "Bot token yoki Chat ID kiritilmagan."
        return
    state.update(listening=True, last_message="Bot buyruqlari tinglanmoqda.")
    offset = None
    while True:
        try:
            params = {"timeout": 25, "allowed_updates": '["message"]'}
            if offset is not None:
                params["offset"] = offset
            response = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params, timeout=35)
            if not response.ok:
                try:
                    reason = response.json().get("description", "Telegram API xatosi")
                except ValueError:
                    reason = f"HTTP {response.status_code}"
                state["last_message"] = f"Bot API xatosi: {reason}"
                time.sleep(5)
                continue
            updates = response.json().get("result", [])
            for update in updates:
                offset = int(update.get("update_id", 0)) + 1
                message = update.get("message", {})
                chat_id = str(message.get("chat", {}).get("id", ""))
                command = _normalize_command(message.get("text") or "")
                if chat_id != allowed_chat or not command:
                    continue
                text, url = _command_text(command)
                # Xabar ichidagi "Postni ochish" havolasi yetarli. Alohida
                # link xabari qolib ketmasligi uchun ikkinchi xabar yuborilmaydi.
                _send(token, allowed_chat, text, show_menu=True, parse_mode="HTML")
        except Exception as exc:
            state["last_message"] = f"Bot tarmoq xatosi: {type(exc).__name__}"
            time.sleep(8)


def start_bot_commands():
    global _started, _process_lock
    if _started:
        return
    # Bir kompyuterda ikki marta app.py ishga tushsa ham getUpdates faqat
    # bitta jarayonda ishlaydi. Aks holda Telegram 409 Conflict qaytaradi.
    lock_path = BASE_DIR / "instance" / "telegram_bot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _process_lock = open(lock_path, "a+b")
        _process_lock.seek(0)
        if not _process_lock.read(1):
            _process_lock.write(b"0")
            _process_lock.flush()
        _process_lock.seek(0)
        import msvcrt
        msvcrt.locking(_process_lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        state["last_message"] = "Bot boshqa UMS jarayonida ishlayapti."
        return
    _started = True
    threading.Thread(target=_command_worker, daemon=True).start()
