import csv
import logging
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import StringIO
from pathlib import Path
from logging.handlers import RotatingFileHandler

from flask import Flask, Response, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from dotenv import load_dotenv
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from services.telegram_monitor import start_realtime_listener, start_scan, state as telegram_state
from services.youtube_monitor import start_auto_youtube_monitoring, start_youtube_scan, state as youtube_state
from services.website_monitor import start_auto_website_monitoring, start_website_scan, state as website_state
from services.rutube_monitor import start_auto_rutube_monitoring, start_rutube_scan, state as rutube_state
from services.facebook_monitor import start_auto_facebook_monitoring, start_facebook_scan, state as facebook_state
from services.instagram_monitor import start_auto_instagram_monitoring, start_instagram_scan, state as instagram_state
from services.google_monitor import start_auto_google_monitoring, start_google_scan, state as google_state
from services.tiktok_monitor import (
    exchange_authorization_code,
    get_authorization_url,
    start_auto_tiktok_monitoring,
    start_tiktok_scan,
    state as tiktok_state,
)
from services.twitter_monitor import start_auto_twitter_monitoring, start_twitter_scan, state as twitter_state
from services.gemini_service import analyze_post, web_search
from services.media_ai import start_media_worker
from services.backup_service import create_backup
from services.telegram_notifier import send_notification, start_bot_commands, state as bot_state
from services.social_publisher import media_kind, publish_job, publisher_status, start_publisher_worker

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "instance" / "ums.db"
PLATFORMS = ("youtube", "rutube", "website", "tiktok", "telegram", "google", "facebook", "instagram", "ok", "twitter")
UZ_TZ = timezone(timedelta(hours=5))
MILITARY_RSS_SOURCES = (
    ("Defense News — Global", "https://www.defensenews.com/arc/outboundfeeds/rss/category/global/?outputType=xml"),
    ("Defense News — Naval", "https://www.defensenews.com/arc/outboundfeeds/rss/category/naval/?outputType=xml"),
    ("Defense News — Air Warfare", "https://www.defensenews.com/arc/outboundfeeds/rss/category/air/?outputType=xml"),
    ("Breaking Defense", "https://breakingdefense.com/feed/"),
    ("USNI News", "https://news.usni.org/feed"),
)
RUTUBE_MILITARY_SOURCES = (
    ("Военный Канал", "https://rutube.ru/channel/30075793/"),
    ("Военное Обозрение Z", "https://rutube.ru/channel/24655147/"),
    ("Интересно про технику", "https://rutube.ru/channel/24839516/"),
    ("БОЕВОЙ РЕЖИМ", "https://rutube.ru/channel/34727868/"),
    ("Оружие России", "https://rutube.ru/channel/27811986/"),
    ("ВОЕННЫЕ НОВОСТИ", "https://rutube.ru/channel/71923448/"),
)

load_dotenv(BASE_DIR / ".env")

# Ochiq va tezkor yangiliklar uchun tayanch Telegram manbalari. Ro'yxatda
# faqat public @username kanallar bor: shaxsiy yoki yopiq guruhlar kiritilmaydi.
CURATED_TELEGRAM_NEWS_SOURCES = (
    ("Kun.uz — rasmiy", "kunuzofficial"),
    ("Daryo — rasmiy", "daryo"),
    ("Daryo — tezkor", "daryo_live"),
    ("Gazeta.uz", "gazetauz"),
    ("QALAMPIR.UZ", "qalampir"),
    ("QALAMPIR — Live", "qalampirlive"),
    ("O'zA — o'zbekcha", "uza_uz"),
    ("O'zA — ruscha", "uzauz"),
    ("O'zA — English", "uzauzenglish"),
    ("Spot.uz", "spotuz"),
    ("Podrobno.uz", "podrobno"),
    ("Kun.uz — Online", "kunonline"),
    ("Xabar.uz", "xabaruzofficial"),
    ("Anhor.uz", "anhoruz"),
    ("Repost.uz", "repostuz"),
    ("Ozodlik radiosi", "ozodlikradiosi"),
    ("BBC News O'zbek", "BBCUzbek"),
    ("Amerika Ovozi — Uzbek", "amerikaovozi"),
    ("O'zbekiston Prezidenti", "shmirziyoyev"),
    ("O'zbekiston TIV", "uzbekmfa"),
    ("Raqamli hukumat", "eGovUz"),
    ("Digital Uzbekistan", "digital_uz"),
    ("Transport vazirligi", "Mintrans_uz"),
    ("Uzbekistan Airports", "uzbairports"),
    ("Uzbekistan Airways", "uzairways"),
    ("O'zbekiston 24 — rasmiy", "uzbekistan24_tvnews"),
    ("BBC Russian", "bbcrussian"),
    ("TASS", "tass_agency"),
    ("RIA Novosti", "rian_ru"),
    ("Interfax", "interfaxonline"),
    ("Kommersant", "kommersant"),
    ("Meduza", "meduzalive"),
    ("The Bell", "thebell_io"),
    ("DW — Главное", "dwglavnoe"),
    ("Настоящее Время", "currenttime"),
    ("The Insider", "theinsider"),
    ("NEXTA Live", "nexta_live"),
    ("Al Jazeera English", "AJEnglish"),
    ("France 24 English", "France24_en"),
    ("TRT World", "trtworld"),
    ("Bellingcat", "bellingcat"),
    ("Rybar", "rybar"),
    ("Rybar — English", "rybar_in_english"),
    ("Rossiya Mudofaa vazirligi", "mod_russia"),
    ("Ukraine Defense Ministry", "DefenceU"),
    ("Ukraine Armed Forces", "GeneralStaffZSU"),
    ("Ukraine Military Media", "milinua"),
    ("ISW", "TheStudyofWar"),
    ("Breaking Defense", "breakingdefense"),
    ("Defense News", "defense_news"),
)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-me-before-deployment")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=int(os.getenv("SESSION_HOURS", "12"))),
)


@app.before_request
def disable_embedded_repost_module():
    """Avto repost UMS monitoringidan ajratilgunga qadar bu ichki oynani yopadi."""
    if request.path == "/reposts" or request.path.startswith("/reposts/"):
        flash("Avto repost UMS dan ajratildi. U alohida dastur sifatida ishlatiladi.", "success")
        return redirect(url_for("dashboard"))
_tiktok_oauth_states = {}


def configure_logging():
    """Loglar o'sib ketmasligi uchun 14 ta 2 MB faylda saqlanadi."""
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    handler = RotatingFileHandler(log_dir / "ums.log", maxBytes=2 * 1024 * 1024, backupCount=14, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    app.logger.setLevel(logging.INFO)
    app.logger.addHandler(handler)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA busy_timeout=30000")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db:
        db.close()


def execute(sql, params=()):
    db = get_db()
    db.execute(sql, params)
    # Tayyor tezkor kanallar ro'yxati faqat bir marta qo'shiladi. URL bo'yicha
    # tekshiruv keyingi ishga tushishlarda dublikat paydo bo'lishini to'xtatadi.
    for source_name, username in CURATED_TELEGRAM_NEWS_SOURCES:
        source_url = f"https://t.me/{username}"
        if not db.execute(
            "SELECT id FROM sources WHERE platform='telegram' AND lower(url)=lower(?)",
            (source_url,),
        ).fetchone():
            db.execute(
                "INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)",
                ("telegram", "@" + username, source_url, now()),
            )
    db.commit()


def init_db():
    DB_PATH.parent.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'analyst', created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sources (
      id INTEGER PRIMARY KEY, platform TEXT NOT NULL, name TEXT NOT NULL,
      url TEXT, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS keywords (
      id INTEGER PRIMARY KEY, value TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS results (
      id INTEGER PRIMARY KEY, platform TEXT NOT NULL, source_name TEXT NOT NULL,
      keyword TEXT, title TEXT NOT NULL, content TEXT, url TEXT, sentiment TEXT DEFAULT 'neutral',
      published_at TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS media_jobs (
      id INTEGER PRIMARY KEY, file_path TEXT NOT NULL, media_type TEXT NOT NULL,
      source_name TEXT NOT NULL, url TEXT, published_at TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'queued', result_id INTEGER, error TEXT, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_messages (
      id INTEGER PRIMARY KEY, result_url TEXT NOT NULL, chat_id TEXT NOT NULL,
      message_id INTEGER NOT NULL, created_at TEXT NOT NULL,
      UNIQUE(result_url, chat_id, message_id)
    );
    CREATE TABLE IF NOT EXISTS telegram_source_cursors (
      source_id INTEGER PRIMARY KEY, last_message_id INTEGER NOT NULL,
      initialized_at TEXT NOT NULL, checked_at TEXT NOT NULL,
      FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS publish_jobs (
      id INTEGER PRIMARY KEY, content TEXT NOT NULL DEFAULT '', media_filename TEXT,
      media_url TEXT, scheduled_at TEXT, status TEXT NOT NULL DEFAULT 'queued',
      error TEXT, created_at TEXT NOT NULL, executed_at TEXT
    );
    CREATE TABLE IF NOT EXISTS publish_deliveries (
      id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, platform TEXT NOT NULL,
      target TEXT, status TEXT NOT NULL DEFAULT 'queued', remote_id TEXT, error TEXT,
      delivered_at TEXT, UNIQUE(job_id, platform),
      FOREIGN KEY(job_id) REFERENCES publish_jobs(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS repost_rules (
      id INTEGER PRIMARY KEY, source_channel TEXT NOT NULL, telegram_target TEXT,
      facebook_enabled INTEGER NOT NULL DEFAULT 0, instagram_enabled INTEGER NOT NULL DEFAULT 0,
      youtube_enabled INTEGER NOT NULL DEFAULT 0, interval_hours INTEGER NOT NULL DEFAULT 12,
      mode TEXT NOT NULL DEFAULT 'interval',
      enabled INTEGER NOT NULL DEFAULT 1, last_source_message_id INTEGER,
      last_job_id INTEGER, last_checked_at TEXT, last_reposted_at TEXT,
      last_status TEXT, created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_results_published ON results(published_at DESC);
    CREATE INDEX IF NOT EXISTS idx_results_platform_published ON results(platform, published_at DESC);
    CREATE INDEX IF NOT EXISTS idx_results_url ON results(url);
    CREATE INDEX IF NOT EXISTS idx_sources_platform_enabled ON sources(platform, enabled);
    CREATE INDEX IF NOT EXISTS idx_media_jobs_status ON media_jobs(status, id);
    CREATE INDEX IF NOT EXISTS idx_bot_messages_url ON bot_messages(result_url);
    CREATE INDEX IF NOT EXISTS idx_telegram_source_cursors_checked ON telegram_source_cursors(checked_at);
    CREATE INDEX IF NOT EXISTS idx_publish_jobs_status_date ON publish_jobs(status, scheduled_at);
    CREATE INDEX IF NOT EXISTS idx_publish_deliveries_job ON publish_deliveries(job_id);
    CREATE INDEX IF NOT EXISTS idx_repost_rules_enabled ON repost_rules(enabled, last_checked_at);
    """)
    if not db.execute("SELECT id FROM users WHERE username='admin'").fetchone():
        db.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)", (
            "admin", generate_password_hash("admin123"), "admin", now()))
    columns = {row[1] for row in db.execute("PRAGMA table_info(results)")}
    if "ai_summary" not in columns:
        db.execute("ALTER TABLE results ADD COLUMN ai_summary TEXT")
    media_columns = {row[1] for row in db.execute("PRAGMA table_info(media_jobs)")}
    if "attempts" not in media_columns:
        db.execute("ALTER TABLE media_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    if "retry_at" not in media_columns:
        db.execute("ALTER TABLE media_jobs ADD COLUMN retry_at TEXT")
    publish_columns = {row[1] for row in db.execute("PRAGMA table_info(publish_deliveries)")}
    if "target" not in publish_columns:
        db.execute("ALTER TABLE publish_deliveries ADD COLUMN target TEXT")
    repost_columns = {row[1] for row in db.execute("PRAGMA table_info(repost_rules)")}
    if "mode" not in repost_columns:
        db.execute("ALTER TABLE repost_rules ADD COLUMN mode TEXT NOT NULL DEFAULT 'interval'")
    if "schedule_times" not in repost_columns:
        db.execute("ALTER TABLE repost_rules ADD COLUMN schedule_times TEXT")
    if "last_schedule_slot" not in repost_columns:
        db.execute("ALTER TABLE repost_rules ADD COLUMN last_schedule_slot TEXT")
    if "run_requested" not in repost_columns:
        db.execute("ALTER TABLE repost_rules ADD COLUMN run_requested INTEGER NOT NULL DEFAULT 0")
    for name, source_url in MILITARY_RSS_SOURCES:
        if not db.execute("SELECT id FROM sources WHERE platform='website' AND url=?", (source_url,)).fetchone():
            db.execute("INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)", ("website", name, source_url, now()))
    for name, source_url in RUTUBE_MILITARY_SOURCES:
        if not db.execute("SELECT id FROM sources WHERE platform='rutube' AND url=?", (source_url,)).fetchone():
            db.execute("INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)", ("rutube", name, source_url, now()))
    google_news_url = "https://news.google.com/rss/"
    if not db.execute("SELECT id FROM sources WHERE platform='google' AND url=?", (google_news_url,)).fetchone():
        db.execute(
            "INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)",
            ("google", "Google News RSS — avtomatik kalit so'z qidiruvi", google_news_url, now()),
        )
    db.commit()
    db.close()


def now():
    return datetime.now(timezone.utc).isoformat()


@app.template_filter("uz_time")
def uz_time(value):
    try:
        moment = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(UZ_TZ).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return value or "—"


@app.template_filter("highlight_keyword")
def highlight_keyword(text, keyword):
    """Post ichidagi topilgan kalit so‘zni xavfsiz qizil belgilash."""
    text = text or ""
    if not keyword:
        return escape(text)
    pieces, last = [], 0
    for match in re.finditer(re.escape(keyword), text, re.IGNORECASE):
        pieces.append(escape(text[last:match.start()]))
        pieces.append(Markup('<span class="keyword-hit">') + escape(match.group()) + Markup("</span>"))
        last = match.end()
    pieces.append(escape(text[last:]))
    return Markup("").join(pieces)


def login_required(roles=None):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("user_id"):
                return redirect(url_for("login"))
            if roles and session.get("role") not in roles:
                flash("Bu bo‘lim uchun ruxsatingiz yo‘q.", "error")
                return redirect(url_for("dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


def _configured(*names):
    """API sozlamalari borligini tekshiradi; maxfiy qiymatni UIga bermaydi."""
    return all(os.getenv(name, "").strip() for name in names)


@app.context_processor
def inject_globals():
    platform_ready = {
        "youtube": _configured("YOUTUBE_API_KEY"),
        "rutube": True,
        "website": True,
        "telegram": _configured("TELEGRAM_API_ID", "TELEGRAM_API_HASH"),
        "google": True,
        "facebook": _configured("FACEBOOK_PAGE_ID", "FACEBOOK_PAGE_ACCESS_TOKEN") and "xatosi" not in facebook_state["last_message"].lower(),
        "instagram": _configured("INSTAGRAM_BUSINESS_ACCOUNT_ID", "INSTAGRAM_ACCESS_TOKEN") and "xatosi" not in instagram_state["last_message"].lower(),
        "tiktok": _configured("TIKTOK_ACCESS_TOKEN"),
        "ok": _configured("OK_APPLICATION_KEY", "OK_APPLICATION_SECRET", "OK_ACCESS_TOKEN"),
        "twitter": _configured("X_BEARER_TOKEN"),
    }
    return {"platforms": PLATFORMS, "current_user": session.get("username"), "current_role": session.get("role"), "telegram_state": telegram_state, "youtube_state": youtube_state, "rutube_state": rutube_state, "website_state": website_state, "facebook_state": facebook_state, "instagram_state": instagram_state, "google_state": google_state, "tiktok_state": tiktok_state, "twitter_state": twitter_state, "platform_ready": platform_ready}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = get_db().execute("SELECT * FROM users WHERE username=?", (request.form.get("username", "").strip(),)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear(); session.update(user_id=user["id"], username=user["username"], role=user["role"])
            return redirect(url_for("dashboard"))
        flash("Login yoki parol noto‘g‘ri.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/profile/password", methods=["GET", "POST"])
@login_required()
def change_password():
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        user = get_db().execute("SELECT password_hash FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if not user or not check_password_hash(user["password_hash"], current):
            flash("Hozirgi parol noto‘g‘ri.", "error")
        elif len(new_password) < 8:
            flash("Yangi parol kamida 8 belgidan iborat bo‘lsin.", "error")
        elif new_password != confirm:
            flash("Yangi parollar bir xil emas.", "error")
        else:
            execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), session["user_id"]))
            flash("Parol muvaffaqiyatli o‘zgartirildi.", "success")
            return redirect(url_for("dashboard"))
    return render_template("change_password.html")


@app.get("/auth/tiktok/connect")
@login_required()
def tiktok_connect():
    """TikTok Login Kit'ga xavfsiz OAuth yo'naltirish."""
    state_token = secrets.token_urlsafe(32)
    _tiktok_oauth_states[state_token] = datetime.now(timezone.utc)
    # Eski state tokenlar xotirada qolmasin.
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
    for value, created_at in list(_tiktok_oauth_states.items()):
        if created_at < cutoff:
            _tiktok_oauth_states.pop(value, None)
    try:
        return redirect(get_authorization_url(state_token))
    except RuntimeError as exc:
        flash(str(exc), "error")
        return redirect(url_for("sources"))


@app.get("/auth/tiktok/callback")
def tiktok_callback():
    """TikTok qaytargan code'ni tokenlarga almashtirib, .env ga saqlaydi."""
    error = request.args.get("error")
    error_description = request.args.get("error_description")
    state_token = request.args.get("state", "")
    code = request.args.get("code", "")
    created_at = _tiktok_oauth_states.pop(state_token, None)
    if error:
        return Response("TikTok ruxsati berilmadi: " + escape(error_description or error), status=400, mimetype="text/plain")
    if not code or not created_at or datetime.now(timezone.utc) - created_at > timedelta(minutes=15):
        return Response("TikTok ulanishi xavfsizlik tekshiruvidan o'tmadi. UMS ichidagi TikTok ulash tugmasini qayta bosing.", status=400, mimetype="text/plain")
    try:
        scopes = exchange_authorization_code(code)
    except Exception as exc:
        app.logger.exception("TikTok OAuth callback failed")
        return Response("TikTok tokeni olinmadi: " + escape(str(exc)), status=400, mimetype="text/plain")
    return Response("TikTok muvaffaqiyatli ulandi. Ruxsatlar: " + escape(scopes or "olindi") + ". Endi UMS yangi videolarni kuzatadi.", mimetype="text/plain")


def dashboard_context():
    db = get_db()
    selected = request.args.get("platform", "all")
    q = request.args.get("q", "").strip()
    today_only = request.args.get("today") == "1"
    where, params = [], []
    if selected in PLATFORMS: where.append("platform=?"); params.append(selected)
    if q: where.append("(title LIKE ? OR content LIKE ? OR keyword LIKE ?)"); params += [f"%{q}%"] * 3
    if today_only:
        where.append("date(datetime(published_at, '+5 hours')) = ?")
        params.append(datetime.now(UZ_TZ).date().isoformat())
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    results = db.execute(f"SELECT * FROM results {clause} ORDER BY published_at DESC LIMIT 100", params).fetchall()
    local_today = datetime.now(UZ_TZ).date().isoformat()
    stats = {"sources": db.execute("SELECT count(*) FROM sources WHERE enabled=1").fetchone()[0], "keywords": db.execute("SELECT count(*) FROM keywords").fetchone()[0], "results": db.execute("SELECT count(*) FROM results").fetchone()[0], "today": db.execute("SELECT count(*) FROM results WHERE date(datetime(published_at, '+5 hours')) = ?", (local_today,)).fetchone()[0]}
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    new_result_ids = {row["id"] for row in results if row["created_at"] >= recent_cutoff}
    keyword_options = db.execute("SELECT value FROM keywords ORDER BY value").fetchall()
    return {"results": results, "stats": stats, "new_result_ids": new_result_ids, "selected": selected, "q": q, "today_only": today_only, "keyword_options": keyword_options}


@app.get("/")
@login_required()
def dashboard():
    return render_template("dashboard.html", **dashboard_context())


@app.get("/monitor-status")
@login_required()
def monitor_status():
    return jsonify({"website_new_alerts": website_state["new_alerts"], "website_running": website_state["running"], "website_last_checked": website_state["last_checked"]})


@app.get("/notifications")
@login_required()
def notifications():
    since = request.args.get("since", "")
    rows = get_db().execute("SELECT platform,source_name,title,created_at FROM results WHERE datetime(created_at) > datetime(?) ORDER BY created_at DESC LIMIT 8", (since,)).fetchall()
    return jsonify({"items": [dict(row) for row in rows], "server_time": now()})


@app.get("/monitoring")
@login_required(("admin", "analyst"))
def monitoring():
    return render_template("monitoring.html")


@app.get("/publisher-media/<path:filename>")
def publisher_media(filename):
    """Meta Instagram bu faylni HTTPS orqali olishi uchun ochiq media manzili.

    Bu endpoint faqat PUBLISH_PUBLIC_BASE_URL tashqi HTTPS manzilga sozlanganda
    ishlatiladi. Flask'ning send_from_directory funksiyasi katalogdan tashqariga
    chiqishga yo'l qo'ymaydi.
    """
    return send_from_directory(BASE_DIR / "instance" / "publisher_media", filename)


@app.route("/publishing", methods=["GET", "POST"])
@login_required(("admin",))
def publishing():
    if request.method == "POST":
        content = request.form.get("content", "").strip()
        media_url = request.form.get("media_url", "").strip()
        selected_platforms = [item for item in request.form.getlist("platforms") if item in ("telegram", "facebook", "instagram")]
        uploaded = request.files.get("media")
        media_filename = ""

        if not selected_platforms:
            flash("Kamida bitta tarmoqni tanlang.", "error")
            return redirect(url_for("publishing"))
        if len(content) > 2200:
            flash("Post matni 2200 belgidan oshmasin.", "error")
            return redirect(url_for("publishing"))
        if uploaded and uploaded.filename and media_url:
            flash("Media fayli yoki HTTPS havolasidan faqat bittasini tanlang.", "error")
            return redirect(url_for("publishing"))
        if uploaded and uploaded.filename:
            safe_name = secure_filename(uploaded.filename)
            kind = media_kind(safe_name)
            if not kind:
                flash("Faqat JPG, PNG, WEBP yoki MP4, MOV video yuklash mumkin.", "error")
                return redirect(url_for("publishing"))
            uploaded.stream.seek(0, 2)
            size = uploaded.stream.tell()
            uploaded.stream.seek(0)
            max_size = int(os.getenv("PUBLISH_MAX_UPLOAD_MB", "45")) * 1024 * 1024
            if size > max_size:
                flash("Media fayli juda katta. Maksimal hajm 45 MB.", "error")
                return redirect(url_for("publishing"))
            media_filename = f"{uuid.uuid4().hex}_{safe_name}"
            media_dir = BASE_DIR / "instance" / "publisher_media"
            media_dir.mkdir(parents=True, exist_ok=True)
            uploaded.save(media_dir / media_filename)
        elif media_url:
            if not media_url.startswith("https://") or not media_kind("", media_url):
                flash("Media havolasi HTTPS va JPG/PNG/WEBP/MP4/MOV kengaytmali bo'lsin.", "error")
                return redirect(url_for("publishing"))

        if not content and not media_filename and not media_url:
            flash("Post matni yoki rasm/video tanlang.", "error")
            return redirect(url_for("publishing"))

        scheduled_at = None
        schedule_value = request.form.get("scheduled_at", "").strip()
        if schedule_value:
            try:
                scheduled_local = datetime.fromisoformat(schedule_value)
                if scheduled_local.tzinfo is None:
                    scheduled_local = scheduled_local.replace(tzinfo=UZ_TZ)
                scheduled_at = scheduled_local.astimezone(timezone.utc).isoformat()
            except ValueError:
                flash("Rejalashtirilgan sana noto'g'ri.", "error")
                return redirect(url_for("publishing"))

        job_status = "scheduled" if scheduled_at and datetime.fromisoformat(scheduled_at) > datetime.now(timezone.utc) else "queued"
        db = get_db()
        cursor = db.execute(
            "INSERT INTO publish_jobs(content,media_filename,media_url,scheduled_at,status,created_at) VALUES(?,?,?,?,?,?)",
            (content, media_filename, media_url, scheduled_at, job_status, now()),
        )
        job_id = cursor.lastrowid
        db.executemany(
            "INSERT INTO publish_deliveries(job_id,platform,status) VALUES(?,?,?)",
            [(job_id, platform, job_status) for platform in selected_platforms],
        )
        db.commit()
        if job_status == "scheduled":
            flash("Post UTC+5 vaqti bo'yicha rejalashtirildi.", "success")
        else:
            ok, message = publish_job(job_id)
            flash(message, "success" if ok else "error")
        return redirect(url_for("publishing"))

    db = get_db()
    jobs = db.execute("SELECT * FROM publish_jobs ORDER BY id DESC LIMIT 20").fetchall()
    delivery_rows = db.execute("SELECT * FROM publish_deliveries WHERE job_id IN (SELECT id FROM publish_jobs ORDER BY id DESC LIMIT 20) ORDER BY id").fetchall()
    delivery_map = {}
    for row in delivery_rows:
        delivery_map.setdefault(row["job_id"], []).append(row)
    return render_template("publishing.html", publisher=publisher_status(), jobs=jobs, delivery_map=delivery_map)


@app.post("/publishing/<int:job_id>/retry")
@login_required(("admin",))
def retry_publish(job_id):
    ok, message = publish_job(job_id)
    flash(message, "success" if ok else "error")
    return redirect(url_for("publishing"))


@app.post("/reposts/manual-upload")
@login_required(("admin",))
def repost_manual_upload():
    """Avto repost oynasidan kompyuterdagi bitta postni darhol joylash."""
    publisher = publisher_status()
    content = request.form.get("content", "").strip()
    uploaded = request.files.get("media")
    telegram_enabled = request.form.get("telegram") == "1"
    facebook_enabled = request.form.get("facebook") == "1"
    instagram_enabled = request.form.get("instagram") == "1"
    telegram_target = normalize_channel(request.form.get("telegram_target", "")) if telegram_enabled else ""
    selected_count = int(telegram_enabled) + int(facebook_enabled) + int(instagram_enabled)

    if not selected_count:
        flash("Kamida bitta qabul qiluvchi tarmoqni tanlang.", "error")
        return redirect(url_for("reposts"))
    if telegram_enabled and not telegram_target:
        flash("Telegram qabul qiluvchi kanalining @usernamei yoki t.me havolasini yozing.", "error")
        return redirect(url_for("reposts"))
    if telegram_enabled and not publisher["telegram_bot"]:
        flash("Telegram bot tokeni sozlanmagan.", "error")
        return redirect(url_for("reposts"))
    if facebook_enabled and not publisher["facebook"]:
        flash("Facebook Page tokeni ulanmagan.", "error")
        return redirect(url_for("reposts"))
    if instagram_enabled and not publisher["instagram"]:
        flash("Instagram tokeni ulanmagan.", "error")
        return redirect(url_for("reposts"))
    if len(content) > 2200:
        flash("Post matni 2200 belgidan oshmasin.", "error")
        return redirect(url_for("reposts"))
    if not uploaded or not uploaded.filename:
        flash("Kompyuterdan rasm yoki MP4 video tanlang.", "error")
        return redirect(url_for("reposts"))

    safe_name = secure_filename(uploaded.filename)
    if not media_kind(safe_name):
        flash("Faqat JPG, PNG, WEBP yoki MP4/MOV video yuklash mumkin.", "error")
        return redirect(url_for("reposts"))
    uploaded.stream.seek(0, 2)
    size = uploaded.stream.tell()
    uploaded.stream.seek(0)
    max_size = int(os.getenv("PUBLISH_MAX_UPLOAD_MB", "45")) * 1024 * 1024
    if size > max_size:
        flash("Media fayli juda katta. Maksimal hajm 45 MB.", "error")
        return redirect(url_for("reposts"))
    if instagram_enabled and not publisher["instagram_public_media"]:
        flash("Instagramga video/rasm yuborish uchun .env ichida PUBLISH_PUBLIC_BASE_URL HTTPS manzili kerak.", "error")
        return redirect(url_for("reposts"))

    media_filename = f"{uuid.uuid4().hex}_{safe_name}"
    media_dir = BASE_DIR / "instance" / "publisher_media"
    media_dir.mkdir(parents=True, exist_ok=True)
    uploaded.save(media_dir / media_filename)

    db = get_db()
    cursor = db.execute(
        "INSERT INTO publish_jobs(content,media_filename,media_url,status,created_at) VALUES(?,?,?,?,?)",
        (content, media_filename, "", "queued", now()),
    )
    job_id = cursor.lastrowid
    deliveries = []
    if telegram_enabled:
        deliveries.append((job_id, "telegram", telegram_target, "queued"))
    if facebook_enabled:
        deliveries.append((job_id, "facebook", "", "queued"))
    if instagram_enabled:
        deliveries.append((job_id, "instagram", "", "queued"))
    db.executemany("INSERT INTO publish_deliveries(job_id,platform,target,status) VALUES(?,?,?,?)", deliveries)
    db.commit()
    ok, message = publish_job(job_id)
    flash(message, "success" if ok else "error")
    return redirect(url_for("reposts"))


@app.route("/reposts", methods=["GET", "POST"])
@login_required(("admin",))
def reposts():
    publisher = publisher_status()
    if request.method == "POST":
        source_channel = normalize_channel(request.form.get("source_channel", ""))
        telegram_enabled = request.form.get("telegram") == "1"
        telegram_target = normalize_channel(request.form.get("telegram_target", "")) if telegram_enabled else ""
        facebook_enabled = request.form.get("facebook") == "1"
        instagram_enabled = request.form.get("instagram") == "1"
        mode = request.form.get("mode", "realtime")
        schedule_times = normalize_schedule_times(request.form.get("schedule_times", ""))
        if not source_channel:
            flash("Manba Telegram kanali @username yoki t.me havola ko'rinishida bo'lsin.", "error")
        elif telegram_target == source_channel and telegram_target:
            flash("Manba va qabul qiluvchi Telegram kanali bir xil bo'lmasin.", "error")
        elif telegram_target and not publisher["telegram_bot"]:
            flash("Telegramga repost uchun TELEGRAM_PUBLISH_BOT_TOKEN (yoki mavjud bildirishnoma bot tokeni) kerak.", "error")
        elif facebook_enabled and not publisher["facebook"]:
            flash("Facebook Page posting tokeni ulanmagan.", "error")
        elif instagram_enabled and not publisher["instagram"]:
            flash("Instagram posting tokeni ulanmagan.", "error")
        elif not telegram_target and not facebook_enabled and not instagram_enabled:
            flash("Kamida bitta qabul qiluvchi tarmoqni tanlang.", "error")
        elif mode not in ("realtime", "interval", "schedule"):
            flash("Avtomatlashtirish rejimi noto'g'ri.", "error")
        elif mode == "schedule" and not schedule_times:
            flash("Vaqtni 10:15, 19:39 ko'rinishida kiriting. Eng ko'pi 8 ta vaqt bo'lishi mumkin.", "error")
        else:
            duplicate = get_db().execute(
                """SELECT id FROM repost_rules
                   WHERE lower(source_channel)=lower(?)
                     AND COALESCE(telegram_target,'')=?
                     AND facebook_enabled=? AND instagram_enabled=?
                     AND mode=? AND COALESCE(schedule_times,'')=? LIMIT 1""",
                (source_channel, telegram_target, int(facebook_enabled), int(instagram_enabled), mode, schedule_times),
            ).fetchone()
            if duplicate:
                flash("Bu manba, qabul qiluvchilar va vaqtlar bilan avto-repost qoidasi avval qo'shilgan.", "error")
            else:
                initial_status = f"Jadval kutilmoqda: {schedule_times} (UTC+5)." if mode == "schedule" else "Yangi qoida. Tekshirish navbatda."
                execute(
                    "INSERT INTO repost_rules(source_channel,telegram_target,facebook_enabled,instagram_enabled,interval_hours,mode,schedule_times,created_at,last_status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (source_channel, telegram_target, int(facebook_enabled), int(instagram_enabled), 12, mode, schedule_times, now(), initial_status),
                )
                if mode == "schedule":
                    flash(f"Avto repost qoidasi qo'shildi. U har kuni UTC+5 bo'yicha {schedule_times} da ishlaydi.", "success")
                else:
                    flash("Avto repost qoidasi qo'shildi. Yangi post rejimi darhol, 12 soatlik rejim esa 1 daqiqa ichida tekshiriladi.", "success")
        return redirect(url_for("reposts"))
    rules = get_db().execute("SELECT * FROM repost_rules ORDER BY id DESC").fetchall()
    return render_template("reposts.html", rules=rules, publisher=publisher)


@app.post("/reposts/<int:rule_id>/toggle")
@login_required(("admin",))
def toggle_repost(rule_id):
    execute("UPDATE repost_rules SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (rule_id,))
    return redirect(url_for("reposts"))


@app.post("/reposts/<int:rule_id>/run")
@login_required(("admin",))
def run_repost(rule_id):
    if request_repost_now(rule_id):
        flash("Tekshirish navbatga qo'yildi. Telegram orqali 1 daqiqa ichida bajariladi.", "success")
    else:
        flash("Faol avto repost qoidasi topilmadi.", "error")
    return redirect(url_for("reposts"))


@app.post("/reposts/<int:rule_id>/delete")
@login_required(("admin",))
def delete_repost(rule_id):
    execute("DELETE FROM repost_rules WHERE id=?", (rule_id,))
    flash("Avto repost qoidasi o'chirildi.", "success")
    return redirect(url_for("reposts"))


@app.post("/web-search")
@login_required()
def web_search_route():
    query = request.form.get("keyword_query", "").strip() or request.form.get("query", "").strip()
    if not query:
        flash("Web qidiruv so‘rovini yozing.", "error")
        return redirect(url_for("dashboard"))
    try:
        answer, sources = web_search(query)
        return render_template("dashboard.html", web_result={"query": query, "answer": answer, "sources": sources}, **dashboard_context())
    except RuntimeError as exc:
        flash(str(exc), "error")
        return redirect(url_for("dashboard"))
    except Exception as exc:
        print(f"Gemini web qidiruv xatosi: {type(exc).__name__}")
        flash("Gemini web qidiruvi ishlamadi. API kalitini va Google AI Studio ruxsatlarini tekshiring.", "error")
        return redirect(url_for("dashboard"))


@app.post("/results/<int:result_id>/analyze")
@login_required()
def analyze_result(result_id):
    result = get_db().execute("SELECT * FROM results WHERE id=?", (result_id,)).fetchone()
    if not result:
        flash("Natija topilmadi.", "error")
        return redirect(url_for("dashboard"))
    try:
        summary = analyze_post(result["title"], result["content"], result["platform"])
        execute("UPDATE results SET ai_summary=? WHERE id=?", (summary, result_id))
        flash("Gemini tahlili tayyor.", "success")
    except Exception as exc:
        print(f"Gemini tahlil xatosi: {type(exc).__name__}")
        flash("Gemini tahlili ishlamadi. API kalitini va Google AI Studio ruxsatlarini tekshiring.", "error")
    return redirect(url_for("dashboard"))


@app.route("/sources", methods=["GET", "POST"])
@login_required(("admin", "analyst"))
def sources():
    if request.method == "POST":
        platform, name, source_url = request.form.get("platform"), request.form.get("name", "").strip(), request.form.get("url", "").strip()
        if platform not in PLATFORMS or not name:
            flash("Platforma va manba nomini to‘ldiring.", "error")
        else:
            existing = get_db().execute(
                "SELECT id FROM sources WHERE platform=? AND (lower(name)=lower(?) OR (?<>'' AND url=?))",
                (platform, name, source_url, source_url),
            ).fetchone()
            if existing:
                flash("Bu manba avvaldan qo‘shilgan.", "error")
            else:
                execute("INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)", (platform, name, source_url, now()))
                flash("Manba qo‘shildi.", "success")
        return redirect(url_for("sources"))
    source_q = request.args.get("source_q", "").strip()
    source_platform = request.args.get("source_platform", "all")
    source_status = request.args.get("source_status", "all")
    page = max(request.args.get("page", 1, type=int), 1)
    where, params = [], []
    if source_platform in PLATFORMS:
        where.append("platform=?")
        params.append(source_platform)
    if source_status == "active":
        where.append("enabled=1")
    elif source_status == "paused":
        where.append("enabled=0")
    if source_q:
        where.append("(name LIKE ? OR url LIKE ?)")
        params.extend([f"%{source_q}%", f"%{source_q}%"])
    clause = " WHERE " + " AND ".join(where) if where else ""
    rows = get_db().execute(f"SELECT * FROM sources{clause} ORDER BY id DESC", params).fetchall()
    per_page = 20
    source_groups, source_pages = {}, {}
    for platform in PLATFORMS:
        items = [row for row in rows if row["platform"] == platform]
        pages = max((len(items) + per_page - 1) // per_page, 1)
        current_page = min(page, pages)
        start = (current_page - 1) * per_page
        source_groups[platform] = items[start:start + per_page]
        source_pages[platform] = {"total": len(items), "page": current_page, "pages": pages}
    return render_template("sources.html", source_groups=source_groups, source_pages=source_pages, source_q=source_q, source_platform=source_platform, source_status=source_status, bot_state=bot_state)


@app.post("/bot/test")
@login_required(("admin", "analyst"))
def test_telegram_bot():
    try:
        ok, message = send_notification("UMS sinovi", "Tizim", "sinov", "Bot ulanishi muvaffaqiyatli tekshirildi.")
    except Exception:
        app.logger.exception("Telegram bot test failed")
        ok, message = False, "Bot sinovida kutilmagan xato yuz berdi."
    flash(message, "success" if ok else "error")
    return redirect(url_for("sources"))


@app.post("/sources/<int:source_id>/toggle")
@login_required(("admin", "analyst"))
def toggle_source(source_id):
    execute("UPDATE sources SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (source_id,))
    return redirect(url_for("sources"))


@app.post("/sources/<int:source_id>/delete")
@login_required(("admin", "analyst"))
def delete_source(source_id):
    execute("DELETE FROM sources WHERE id=?", (source_id,))
    flash("Manba o‘chirildi.", "success")
    return redirect(url_for("sources"))


@app.post("/sources/add-military-rss")
@login_required(("admin", "analyst"))
def add_military_rss():
    # Bu havolalar RSS formatda bo‘lib, kalit so‘zlar bo‘yicha bepul o‘qiladi.
    db, added = get_db(), 0
    for name, source_url in MILITARY_RSS_SOURCES:
        exists = db.execute("SELECT id FROM sources WHERE platform='website' AND url=?", (source_url,)).fetchone()
        if not exists:
            db.execute("INSERT INTO sources(platform,name,url,created_at) VALUES(?,?,?,?)", ("website", name, source_url, now()))
            added += 1
    db.commit()
    flash(f"{added} ta harbiy yangiliklar RSS manbasi qo‘shildi." if added else "Harbiy yangiliklar RSS manbalari avvaldan qo‘shilgan.", "success")
    return redirect(url_for("sources"))


@app.post("/telegram/scan")
@login_required(("admin", "analyst"))
def telegram_scan():
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started, message = start_scan(days=days)
    flash(message, "success" if started else "error")
    return redirect(url_for("sources"))


@app.post("/youtube/scan")
@login_required(("admin", "analyst"))
def youtube_scan():
    flash("YouTube tarixiy skaneri o‘chirilgan. Faqat yangi videolar avtomatik olinadi.", "error")
    return redirect(url_for("sources"))
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started, message = start_youtube_scan(days=days)
    flash(message, "success" if started else "error")
    return redirect(url_for("sources"))


@app.post("/facebook/scan")
@login_required(("admin", "analyst"))
def facebook_scan():
    flash("Facebook tarixiy skaneri o‘chirilgan. Faqat yangi postlar avtomatik olinadi.", "error")
    return redirect(request.referrer or url_for("sources"))
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started, message = start_facebook_scan(days=days)
    flash(message, "success" if started else "error")
    return redirect(request.referrer or url_for("sources"))


@app.post("/rutube/scan")
@login_required(("admin", "analyst"))
def rutube_scan():
    flash("RuTube tarixiy skaneri o‘chirilgan. Faqat yangi videolar avtomatik olinadi.", "error")
    return redirect(url_for("sources"))
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started, message = start_rutube_scan(days=days)
    flash(message, "success" if started else "error")
    return redirect(url_for("sources"))


@app.post("/sources/scan-all")
@login_required(("admin", "analyst"))
def scan_all_sources():
    """Ulangan barcha manbalarni bitta davr bilan ishga tushiradi."""
    flash("Tarixiy skan o‘chirilgan. Barcha tarmoqlar faqat yangi postlarni real vaqtda kuzatadi.", "success")
    return redirect(url_for("sources"))
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started = []
    # Telegram alohida real-time listener orqali faqat yangi postlarni oladi.
    for label, starter in (("YouTube", start_youtube_scan), ("RuTube", start_rutube_scan), ("Web/RSS", start_website_scan), ("Google", start_google_scan), ("Facebook", start_facebook_scan), ("Instagram", start_instagram_scan), ("TikTok", start_tiktok_scan), ("X", start_twitter_scan)):
        ok, _message = starter(days=days)
        if ok:
            started.append(label)
    if started:
        flash(f"{', '.join(started)} uchun {days} kunlik skan boshlandi.", "success")
    else:
        flash("Skanlar allaqachon ishlayapti yoki manbalar ulanmagan.", "error")
    return redirect(url_for("sources"))


@app.post("/website/scan")
@login_required(("admin", "analyst"))
def website_scan():
    flash("Web/RSS tarixiy skaneri o‘chirilgan. Faqat yangi xabarlar avtomatik olinadi.", "error")
    return redirect(request.referrer or url_for("dashboard"))
    try:
        days = int(request.form.get("days", 1))
    except ValueError:
        days = 1
    if days not in (1, 3, 7, 30):
        days = 1
    started, message = start_website_scan(days=days)
    flash(message, "success" if started else "error")
    return redirect(request.referrer or url_for("dashboard"))


@app.post("/results/cleanup/two-hours")
@login_required(("admin", "analyst"))
def cleanup_two_hours():
    db = get_db()
    cutoff = datetime.now(UZ_TZ) - timedelta(hours=2)
    old_ids = []
    for row in db.execute("SELECT id, published_at FROM results"):
        try:
            published = datetime.fromisoformat(row["published_at"].replace("Z", "+00:00"))
            published = published if published.tzinfo else published.replace(tzinfo=timezone.utc)
            if published.astimezone(UZ_TZ) < cutoff:
                old_ids.append(row["id"])
        except (TypeError, ValueError):
            old_ids.append(row["id"])
    deleted = 0
    if old_ids:
        placeholders = ",".join("?" for _ in old_ids)
        deleted = db.execute(f"DELETE FROM results WHERE id IN ({placeholders})", old_ids).rowcount
    db.commit()
    flash(f"{deleted} ta 2 soatdan oldingi topilma o‘chirildi.", "success")
    return redirect(url_for("dashboard"))


@app.post("/results/<int:result_id>/delete")
@login_required(("admin", "analyst"))
def delete_result(result_id):
    deleted = get_db().execute("DELETE FROM results WHERE id=?", (result_id,)).rowcount
    get_db().commit()
    flash("Post o‘chirildi." if deleted else "Post topilmadi.", "success" if deleted else "error")
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/keywords", methods=["GET", "POST"])
@login_required(("admin", "analyst"))
def keywords():
    if request.method == "POST":
        value = request.form.get("value", "").strip().lower()
        if value:
            try: execute("INSERT INTO keywords(value,created_at) VALUES(?,?)", (value, now())); flash("Kalit so‘z qo‘shildi.", "success")
            except sqlite3.IntegrityError: flash("Bu kalit so‘z allaqachon bor.", "error")
        return redirect(url_for("keywords"))
    return render_template("keywords.html", keywords=get_db().execute("SELECT * FROM keywords ORDER BY id DESC").fetchall())


@app.post("/keywords/<int:keyword_id>/delete")
@login_required(("admin", "analyst"))
def delete_keyword(keyword_id):
    execute("DELETE FROM keywords WHERE id=?", (keyword_id,))
    return redirect(url_for("keywords"))


@app.get("/analytics")
@login_required()
def analytics():
    db = get_db()
    by_platform = db.execute("SELECT platform, count(*) total FROM results GROUP BY platform ORDER BY total DESC").fetchall()
    by_keyword = db.execute("SELECT COALESCE(keyword,'Boshqa') keyword, count(*) total FROM results GROUP BY keyword ORDER BY total DESC LIMIT 10").fetchall()
    return render_template("analytics.html", by_platform=by_platform, by_keyword=by_keyword)


@app.get("/reports")
@login_required()
def reports():
    return render_template("reports.html")


@app.get("/export/csv")
@login_required()
def export_csv():
    rows = get_db().execute("SELECT platform,source_name,keyword,title,content,url,sentiment,published_at FROM results ORDER BY published_at DESC").fetchall()
    out = StringIO(); writer = csv.writer(out); writer.writerow(["Platforma", "Manba", "Kalit so‘z", "Sarlavha", "Matn", "Havola", "Kayfiyat", "Sana"])
    writer.writerows([tuple(row) for row in rows])
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=ums-results.csv"})


@app.route("/users", methods=["GET", "POST"])
@login_required(("admin",))
def users():
    if request.method == "POST":
        username, password, role = request.form.get("username", "").strip(), request.form.get("password", ""), request.form.get("role")
        if username and len(password) >= 6 and role in ("admin", "analyst", "viewer"):
            try: execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)", (username, generate_password_hash(password), role, now())); flash("Foydalanuvchi yaratildi.", "success")
            except sqlite3.IntegrityError: flash("Bu login band.", "error")
        else: flash("Login, kamida 6 belgili parol va rol kiriting.", "error")
        return redirect(url_for("users"))
    return render_template("users.html", users=get_db().execute("SELECT id,username,role,created_at FROM users ORDER BY id").fetchall())


@app.get("/modules/<platform>")
@login_required()
def module(platform):
    if platform not in PLATFORMS: return redirect(url_for("dashboard"))
    return render_template("module.html", platform=platform)


if __name__ == "__main__":
    configure_logging()
    init_db()
    try:
        backup = create_backup(BASE_DIR, keep=int(os.getenv("BACKUP_KEEP_DAYS", "14")))
        if backup:
            app.logger.info("Database backup created: %s", backup.name)
    except Exception:
        app.logger.exception("Database backup failed")
    start_realtime_listener()
    start_media_worker()
    start_bot_commands()
    start_publisher_worker()
    start_auto_website_monitoring(interval_seconds=int(os.getenv("WEBSITE_SCAN_SECONDS", "600")))
    start_auto_youtube_monitoring(interval_seconds=int(os.getenv("YOUTUBE_SCAN_SECONDS", "60")))
    start_auto_rutube_monitoring(interval_seconds=int(os.getenv("RUTUBE_SCAN_SECONDS", "1800")))
    start_auto_facebook_monitoring(interval_seconds=int(os.getenv("FACEBOOK_SCAN_SECONDS", "900")))
    start_auto_instagram_monitoring(interval_seconds=int(os.getenv("INSTAGRAM_SCAN_SECONDS", "900")))
    start_auto_google_monitoring(interval_seconds=int(os.getenv("GOOGLE_SCAN_SECONDS", "3600")))
    start_auto_tiktok_monitoring(interval_seconds=int(os.getenv("TIKTOK_SCAN_SECONDS", "900")))
    start_auto_twitter_monitoring(interval_seconds=int(os.getenv("TWITTER_SCAN_SECONDS", "900")))
    # Lokal tarmoqdagi qurilmalar uchun: http://KOMPYUTER_IP:5000
    app.run(host="0.0.0.0", debug=False, port=5000)
