import base64
import json
import logging
import os
import re
import sqlite3
import threading
import time
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from services.telegram_notifier import send_notification

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "instance" / "ums.db"
state = {"running": False, "last_message": "AI media tahlili hali ishga tushmagan.", "processed": 0}
_started = False
_ocr_reader = None
_whisper_model = None
_cuda_dll_handles = []
logger = logging.getLogger(__name__)


# Ollama ba'zan `NONE — no MILITARY_PERSON found` kabi izohli javob beradi.
# Shunda faqat `MILITARY_PERSON` so'zini qidirish noto'g'ri ijobiy natija
# berardi. Birinchi qatordagi qat'iy yorliqdan boshqa javoblar NONE hisoblanadi.
_VISION_LABELS = ("WEAPON", "MILITARY_PERSON", "MILITARY_VEHICLE", "NONE")
_UNIFORM_EVIDENCE_GROUPS = (
    ("shoulder board", "shoulder boards", "epaulette", "epaulettes", "pogon"),
    ("rank star", "rank stars"),
    ("service insignia", "military insignia", "insignia"),
    ("service badge", "service badges", "badge", "badges"),
    ("medal", "medals"),
    ("peaked cap", "service cap", "service hat", "beret"),
    ("military patch", "police patch", "unit patch", "shoulder patch"),
)
_FIELD_UNIFORM_EVIDENCE_GROUPS = (
    ("camouflage uniform", "camouflage", "field uniform", "combat uniform"),
    ("military boots", "combat boots", "tactical boots"),
    ("helmet", "military helmet", "tactical helmet"),
    ("tactical vest", "load-bearing vest", "body armor"),
    ("barracks", "military barracks", "field camp", "military field"),
)
_CYRILLIC_TO_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "ғ": "g", "д": "d", "е": "e", "ё": "yo", "ж": "j",
    "з": "z", "и": "i", "й": "y", "к": "k", "қ": "q", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "x", "ҳ": "h", "ц": "s",
    "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _normalise_match_text(value):
    """Lotin/kirill yozuvi hamda tinish belgilarini bitta qidiruv formatiga keltiradi."""
    value = str(value or "").casefold().translate(_CYRILLIC_TO_LATIN)
    return " ".join(re.findall(r"[a-z0-9]+", value))


def _find_keyword(text, keywords):
    """Aniq, qisman va kichik STT xatoli kalit so'zlarni topadi."""
    normal_text = _normalise_match_text(text)
    padded = f" {normal_text} "
    normal_keywords = []
    for word in keywords:
        normal_word = _normalise_match_text(word)
        if normal_word:
            normal_keywords.append((str(word), normal_word))
            if f" {normal_word} " in padded:
                return str(word)

    tokens = set(normal_text.split())

    # Ko'p so'zli kalitdan muhim qismi aytilsa ham xabar chiqsin. Masalan,
    # "mudofaa vaziri bordi" uchun "mudofaa" yoki "prezidentimiz bordilar"
    # uchun "prezidentimiz" yetarli. Faqat 6+ belgili qism olinadi — "qism",
    # "bordi" kabi umumiy so'zlar yolg'iz o'zi noto'g'ri signal bermasin.
    for original, target in normal_keywords:
        parts = target.split()
        if len(parts) < 2:
            continue
        for part in parts:
            if len(part) < 6:
                continue
            if any(token == part or token.startswith(part) or part.startswith(token) for token in tokens if len(token) >= 4):
                return original

    # Whisper "harbiy"ni "harbi" yoki "qurol"ni "qrol" deb yozib qo'yishi
    # mumkin. Faqat 5+ belgili yakka so'zda va juda yaqin bo'lsa qabul qilinadi.
    for original, target in normal_keywords:
        if " " in target or len(target) < 4:
            continue
        for token in tokens:
            if (token.startswith(target) or target.startswith(token)) and min(len(token), len(target)) >= 4:
                return original
            if abs(len(token) - len(target)) <= 2 and SequenceMatcher(None, token, target).ratio() >= 0.86:
                return original
    return None


def _parse_vision_label(response):
    """Ollama javobidan faqat boshidagi tasnif yorlig'ini oladi."""
    value = str(response or "").strip().upper().lstrip("\"'`-–— ")
    # LLaVA ba'zan aniq javobdan oldin `OUTPUT:` yoki `ANSWER:` yozadi.
    # Bu prefiks sabab haqiqiy WEAPON/MILITARY_PERSON javobi NONE bo'lib
    # qolmasligi kerak.
    value = re.sub(r"^(?:OUTPUT|ANSWER|CLASSIFICATION)\s*:\s*", "", value)
    match = re.match(r"^(?:LABEL\s*:\s*)?(WEAPON|MILITARY_PERSON|MILITARY_VEHICLE|NONE)\b", value)
    return match.group(1) if match else "NONE"


def _has_strict_uniform_evidence(response):
    """Harbiy forma yoki yulduz/pogon kabi aniq xizmat belgisi borligini tasdiqlaydi."""
    value = str(response or "").strip().lower()
    # Ayrim model javoblari `OUTPUT: UNIFORM: YES` ko'rinishida keladi.
    # Ikkalasi ham bir xil aniq ijobiy javob hisoblanadi.
    value = re.sub(r"^(?:output|answer|classification)\s*:\s*", "", value)
    # LLaVA ayrim kadrda formatga to'liq amal qilmay, `Yes, all people are
    # wearing military uniforms ...` deb tabiiy gap qaytaradi. U faqat
    # boshidan aniq YES bo'lsa va pastdagi ko'rinadigan belgilar bo'lsa qabul
    # qilinadi; taxminli yoki inkor javoblar o'tmaydi.
    match = re.match(r"^(?:uniform\s*:\s*)?yes\b(.*)$", value, flags=re.DOTALL)
    if not match:
        return False
    evidence = match.group(1)
    # Yulduz, pogon, nishon, medal yoki xizmat kepkasi o'zi ham aniq rasmiy
    # belgi hisoblanadi. Dala formasida esa tasodifiy kamuflyaj o'tib
    # ketmasligi uchun kamida ikki mustaqil belgi talab qilinadi.
    official_signs = sum(any(marker in evidence for marker in group) for group in _UNIFORM_EVIDENCE_GROUPS)
    field_signs = sum(any(marker in evidence for marker in group) for group in _FIELD_UNIFORM_EVIDENCE_GROUPS)
    return official_signs >= 1 or field_signs >= 2


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _vision_model():
    """O'rnatilgan eng kuchli lokal ko'rish modelini avtomatik tanlaydi.

    Qwen3-VL bo'lsa u tanlanadi; model yuklanayotgan yoki Ollama vaqtincha
    javob bermayotgan paytda mavjud LLaVA zaxira sifatida ishlayveradi.
    """
    load_dotenv(BASE_DIR / ".env")
    configured = os.getenv("OLLAMA_VISION_MODEL", "auto").strip()
    fallback = os.getenv("OLLAMA_VISION_FALLBACK_MODEL", "llava:7b").strip() or "llava:7b"
    if configured.lower() not in {"", "auto", "automatic"}:
        return configured
    try:
        response = requests.get("http://127.0.0.1:11434/api/tags", timeout=3)
        response.raise_for_status()
        installed = {str(item.get("name", "")).lower() for item in response.json().get("models", [])}
        for candidate in ("qwen3-vl:8b", "qwen2.5vl:7b", fallback):
            if candidate.lower() in installed:
                return candidate
    except requests.RequestException:
        pass
    return fallback


def enqueue_media(file_path, media_type, source_name, url, published_at):
    # Telegram listener, AI worker va web-ilova bir vaqtda SQLite'ga murojaat
    # qilishi mumkin. Fayl yuklanib, navbat yozilmay qolmasligi uchun lock
    # holatida bir necha marta qayta uriniladi.
    last_error = None
    for attempt in range(5):
        conn = None
        try:
            conn = _db()
            # Bir xil post qayta event bo'lib kelganda ikki marta tahlil qilinmasin.
            existing = conn.execute("SELECT id FROM media_jobs WHERE url=?", (url,)).fetchone() if url else None
            if existing:
                return existing["id"]
            conn.execute(
                "INSERT INTO media_jobs(file_path,media_type,source_name,url,published_at,status,attempts,created_at) "
                "VALUES(?,?,?,?,?,'queued',0,?)",
                (str(file_path), media_type, source_name, url, published_at, datetime.now(timezone.utc).isoformat()),
            )
            job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            return job_id
        except sqlite3.OperationalError as exc:
            last_error = exc
            if "locked" not in str(exc).lower() or attempt == 4:
                raise
            time.sleep(0.4 * (attempt + 1))
        finally:
            if conn is not None:
                conn.close()
    raise last_error or RuntimeError("Media AI navbatiga yozib bo'lmadi.")


def _ocr(image_path):
    try:
        return " ".join(_get_ocr_reader().readtext(str(image_path), detail=0))
    except Exception:
        return ""


def _get_ocr_reader():
    """OCR modelini bir marta yuklash — har bir post uchun qayta yuklanmasin."""
    global _ocr_reader
    if _ocr_reader is None:
        import easyocr
        try:
            _ocr_reader = easyocr.Reader(["en", "ru"], gpu=True, verbose=False)
        except Exception:
            # GPU ishlamasa ham monitoring to'xtab qolmasin.
            _ocr_reader = easyocr.Reader(["en", "ru"], gpu=False, verbose=False)
    return _ocr_reader


def _ocr_frames(images):
    """Videodan olingan kadrlardagi yozuvlarni ham o'qiydi."""
    try:
        import cv2
        import numpy as np
        reader = _get_ocr_reader()
        texts = []
        for encoded in images:
            raw = base64.b64decode(encoded)
            frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is not None:
                texts.extend(reader.readtext(frame, detail=0))
        return " ".join(texts)
    except Exception:
        return ""


def _configure_cuda_dlls():
    """Lokal o'rnatilgan NVIDIA DLLlarini Whisper ishga tushishidan oldin ulaydi."""
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return
    gpu_root = BASE_DIR / "gpu_runtime" / "nvidia"
    for folder in (
        gpu_root / "cublas" / "bin",
        gpu_root / "cudnn" / "bin",
        gpu_root / "cuda_runtime" / "bin",
        gpu_root / "cuda_nvrtc" / "bin",
    ):
        if folder.is_dir():
            try:
                # Handle saqlanmasa Python uni darhol yopib, Windows DLL
                # qidiruv manzilidan olib tashlaydi.
                if not any(str(folder) == str(existing[0]) for existing in _cuda_dll_handles):
                    _cuda_dll_handles.append((folder, os.add_dll_directory(str(folder))))
                    current_path = os.environ.get("PATH", "")
                    if str(folder).lower() not in current_path.lower():
                        os.environ["PATH"] = str(folder) + os.pathsep + current_path
            except OSError:
                pass


def _transcribe(media_path, language=None):
    global _whisper_model
    try:
        _configure_cuda_dlls()
        from faster_whisper import WhisperModel
        requested_device = os.getenv("WHISPER_DEVICE", "cpu").strip().lower()
        if _whisper_model is None:
            # GPU foydalanuvchi .env ichida yoqilganida birinchi bo'lib CUDA
            # ishlatiladi. Kerakli CUDA DLL bo'lmasa monitoring to'xtamasdan
            # avtomatik CPU rejimiga qaytadi.
            compute_type = "float16" if requested_device == "cuda" else "int8"
            try:
                _whisper_model = WhisperModel(
                    os.getenv("WHISPER_MODEL", "small"),
                    device=requested_device,
                    compute_type=compute_type,
                )
            except Exception:
                if requested_device != "cuda":
                    raise
                _whisper_model = WhisperModel(
                    os.getenv("WHISPER_MODEL", "small"),
                    device="cpu",
                    compute_type="int8",
                )
        # Kalit so'z monitoringi uchun to'liq adabiy transkript kerak emas.
        # VAD sukutlarni tashlab, tezroq birinchi natijani beradi.
        try:
            options = {
                "beam_size": 1,
                "vad_filter": True,
                "condition_on_previous_text": False,
            }
            if language:
                options["language"] = language
            segments, _info = _whisper_model.transcribe(str(media_path), **options)
        except Exception:
            # Ayrim Windows tizimida model CUDA'da ochiladi, ammo birinchi
            # audio kadrida cublas/cudnn DLL yetishmasligi bilinadi. Shu
            # holatda post navbatini xato qilmay, o'sha zahoti CPUga o'tadi.
            if requested_device != "cuda":
                raise
            _whisper_model = WhisperModel(
                os.getenv("WHISPER_MODEL", "small"),
                device="cpu",
                compute_type="int8",
            )
            options = {
                "beam_size": 1,
                "vad_filter": True,
                "condition_on_previous_text": False,
            }
            if language:
                options["language"] = language
            segments, _info = _whisper_model.transcribe(str(media_path), **options)
        return " ".join(segment.text.strip() for segment in segments)
    except Exception as exc:
        detail = str(exc).replace("\n", " ")[:260]
        raise RuntimeError(f"Video nutqi tahlil qilinmadi: {type(exc).__name__}: {detail}") from exc


def _transcribe_with_keywords(media_path, keywords):
    """Noto'g'ri til aniqlash sabab kalit so'z o'tib ketmasligi uchun qayta tekshiruv."""
    best_transcript = ""
    last_error = None
    for language in (None, "uz", "ru"):
        try:
            transcript = _transcribe(media_path, language=language)
        except RuntimeError as exc:
            last_error = exc
            continue
        if len(transcript) > len(best_transcript):
            best_transcript = transcript
        matched = _find_keyword(transcript, keywords)
        if matched:
            return matched, transcript
    if not best_transcript and last_error:
        raise last_error
    return None, best_transcript


def _video_frames(video_path):
    try:
        import cv2
        capture = cv2.VideoCapture(str(video_path))
        total = max(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), 1)
        frames = []
        # Katta videodan 3 ta ixcham kadr olinadi. 9 ta katta kadr LLaVA'ni
        # sekinlatib yoki xatoga olib kelishi mumkin.
        for point in (0.20, 0.50, 0.80):
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(total * point))
            ok, frame = capture.read()
            if ok:
                height, width = frame.shape[:2]
                if width > 768:
                    frame = cv2.resize(frame, (768, int(height * 768 / width)))
                ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
                if ok:
                    frames.append(base64.b64encode(encoded.tobytes()).decode())
        capture.release()
        return frames
    except Exception:
        return []


def _vision(images):
    """Faqat qat'iy kategoriya qabul qilinadi; yalang 'YES' noto'g'ri ijobiy bo'lishi mumkin."""
    model = _vision_model()
    prompt = ("Classify only visible objects in this image or video frame. Reply with exactly one label and nothing else: "
              "WEAPON, MILITARY_PERSON, MILITARY_VEHICLE, or NONE. "
              "If more than one category is visible, use this fixed priority: WEAPON, then MILITARY_VEHICLE, then MILITARY_PERSON. "
              "WEAPON only for a clearly visible real firearm, rifle, pistol, or other weapon. "
              "MILITARY_PERSON only for a clearly visible soldier, police/special-forces officer, or official service uniform. "
              "A uniform counts only with clear official features such as shoulder boards/epaulettes, rank stars, service insignia, medals, "
              "a service cap, or an official unit patch. Camouflage colour alone is NOT enough. "
              "MILITARY_VEHICLE only for a clearly visible tank, armored vehicle, or military vehicle. "
              "Never use text written in the image. Civilian workers, ordinary security guards, suits, casual clothing, buildings, animals, and ordinary vehicles are NONE. "
              "If uncertain, reply NONE.")
    try:
        response = requests.post(
            "http://127.0.0.1:11434/api/generate",
            json={"model": model, "prompt": prompt, "images": images, "stream": False, "think": False,
                  "options": {"temperature": 0, "seed": 42}},
            timeout=180,
        )
        response.raise_for_status()
        return str(response.json().get("response", ""))
    except requests.ConnectionError as exc:
        raise RuntimeError("Ollama xizmati ulanmagan. Ollama dasturini ishga tushiring.") from exc
    except requests.Timeout as exc:
        raise RuntimeError("Ollama tahlili juda uzoq davom etdi. Videoni kichikroq qiling yoki qayta urinib ko‘ring.") from exc
    except requests.HTTPError as exc:
        raise RuntimeError("Ollama modeli javob bermadi. 'ollama list' bilan llava:7b borligini tekshiring.") from exc
    except ValueError as exc:
        raise RuntimeError("Ollama noto‘g‘ri AI javob qaytardi. Qayta urinib ko‘ring.") from exc


def _uniform_check(images):
    """Umumiy tasniflagich forma rasmini o'tkazib yuborsa, aniq qayta so'rov."""
    model = _vision_model()
    prompt = ("Inspect every person in this image/video frame. Return YES only when an official military, police, Interior Ministry, "
              "or cadet uniform is clearly visible. A green/khaki/camouflage garment on an ordinary civilian is NOT enough. "
              "Return YES when you see one official service sign such as rank stars, shoulder boards/epaulettes, service insignia/badge, medal, "
              "peaked service cap/beret, or unit patch. Also return YES for an unmistakable military field uniform when at least TWO field signs are visible, "
              "for example camouflage uniform plus military/combat boots, helmet, tactical vest, or a barracks/field-military setting. "
              "Civilian workers, guards, suits, and casual clothing are NO. Reply in exactly one format and nothing else: "
              "UNIFORM: YES; EVIDENCE: <visible signs>  OR  UNIFORM: NO.")
    response = requests.post(
        "http://127.0.0.1:11434/api/generate",
        json={"model": model, "prompt": prompt, "images": images, "stream": False, "think": False,
              "options": {"temperature": 0, "seed": 42}},
        timeout=180,
    )
    response.raise_for_status()
    return str(response.json().get("response", ""))


def _object_check(images, candidate):
    """Qurol yoki texnika uchun ikkinchi qat'iy vizual tekshiruv.

    Birinchi tasniflagich faqat tezkor saralash qiladi. Bu so'rov esa
    noto'g'ri ijobiy natijani kamaytirish uchun aynan ko'ringan obyekt va
    dalilni qayta tasdiqlaydi.
    """
    model = _vision_model()
    expected = "real firearm, rifle, pistol, machine gun, grenade, or other real weapon" if candidate == "WEAPON" else "tank, armored personnel carrier, armored combat vehicle, self-propelled artillery, or other unmistakable military vehicle"
    prompt = (
        "Verify only visible objects in this image or video frame. "
        f"The proposed category is {candidate}. Return YES only if a clearly visible {expected} is present. "
        "Do not infer from captions, logos, uniforms, background, or vague shapes. "
        "Reply in exactly one of these formats and nothing else: "
        "VERDICT: YES; EVIDENCE: <specific visible object>  OR  VERDICT: NO."
    )
    response = requests.post(
        "http://127.0.0.1:11434/api/generate",
        json={"model": model, "prompt": prompt, "images": images, "stream": False, "think": False,
              "options": {"temperature": 0, "seed": 42}},
        timeout=180,
    )
    response.raise_for_status()
    return str(response.json().get("response", ""))


def _has_strict_object_evidence(response, candidate):
    """Faqat YES va ko'ringan aniq obyekt yozilganida ijobiy deb qabul qiladi."""
    value = re.sub(r"^(?:output|answer|classification)\s*:\s*", "", str(response or "").strip().lower())
    match = re.match(r"^verdict\s*:\s*yes\s*;\s*evidence\s*:\s*(.+)$", value, flags=re.DOTALL)
    if not match:
        return False
    evidence = match.group(1)
    if candidate == "WEAPON":
        markers = ("weapon", "firearm", "rifle", "pistol", "gun", "machine gun", "grenade", "shotgun")
    else:
        markers = ("tank", "armored", "armoured", "military vehicle", "armored personnel carrier", "artillery")
    return any(marker in evidence for marker in markers)


def _analyze(job, keywords):
    path = Path(job["file_path"])
    if not path.exists():
        raise RuntimeError("Media fayl topilmadi.")
    suffix = path.suffix.lower()
    is_image = suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    is_video = suffix in {".mp4", ".mov", ".mkv", ".avi", ".webm"}
    transcript = ""
    ocr_text = ""
    images = []
    if is_image:
        images = [base64.b64encode(path.read_bytes()).decode()]
    elif is_video:
        images = _video_frames(path)
    else:
        # Audio uchun mezon — nutqda foydalanuvchi kalit so'zi uchrashi.
        matched, transcript = _transcribe_with_keywords(path, keywords)
        if matched:
            return True, matched, transcript[:1200], "Audio nutqida kalit so‘z topildi."
        return False, None, transcript[:1200], "Audio nutqida mos kalit so‘z topilmadi."

    # Video kadr olinmasa, uning audio qismi bo'yicha ham tekshiradi.
    if not images:
        if is_video:
            matched, transcript = _transcribe_with_keywords(path, keywords)
            if matched:
                return True, matched, transcript[:1200], "Video nutqida kalit so‘z topildi."
            return False, None, transcript[:1200], "Video kadri yoki nutqida mos belgi topilmadi."
        return False, None, "", "Media tahlil uchun kadr olinmadi."

    # Avval tezkor vizual tahlil: forma/qurol bo'lsa OCR yoki nutq kutmaydi.
    vision_label = _parse_vision_label(_vision(images))
    if vision_label == "MILITARY_VEHICLE":
        verification = _object_check(images, vision_label)
        evidence = "military vehicle tank" if _has_strict_object_evidence(verification, vision_label) else ""
    elif vision_label == "WEAPON":
        verification = _object_check(images, vision_label)
        evidence = "weapon rifle" if _has_strict_object_evidence(verification, vision_label) else ""
    else:
        evidence = ""
    has_visual_evidence = bool(evidence)
    if not has_visual_evidence:
        # Xodim/forma uchun ikkinchi, qat'iy tekshiruv talab qilinadi. Bu
        # "xodim emas" degan matn yoki oddiy kiyimni harbiy deb o'tkazmaydi.
        uniform_answer = _uniform_check(images)
        if _has_strict_uniform_evidence(uniform_answer):
            evidence += " formal uniform epaulettes service cap"
            has_visual_evidence = True
    if not has_visual_evidence:
        # Qurol/forma bo'lmasa, shundan keyingina rasm yozuvi yoki video
        # nutqi tekshiriladi. Shu tartib forma/qurol postlarini tez chiqaradi.
        if is_image:
            ocr_text = _ocr(path)
            matched = _find_keyword(ocr_text, keywords)
            if matched:
                return True, matched, ocr_text[:1200], f"Rasm ichidagi yozuvda «{matched}» kalit so‘zi topildi."
            return False, None, ocr_text[:1200], "Harbiy vizual belgi yoki rasm yozuvidagi kalit so‘z topilmadi."
        elif is_video:
            _unused_match, transcript = _transcribe_with_keywords(path, keywords)
            ocr_text = _ocr_frames(images) if images else ""
        text = (ocr_text + " " + transcript).strip()
        matched = _find_keyword(text, keywords)
        if matched:
            return True, matched, text[:1200], "Media ichida kalit so‘z topildi."
        return False, None, text[:1200], "Aniq mos belgi topilmadi."
    kind = "rasm" if job["media_type"] == "image" else "video"
    if any(term in evidence for term in ("weapon", "weapons", "gun", "rifle")):
        summary = "Harbiy qurol aniqlandi."
    elif any(term in evidence for term in ("armored vehicle", "armoured vehicle", "military vehicle", "tank", "military equipment")):
        summary = "Harbiy texnika aniqlandi."
    elif any(term in evidence for term in ("swat", "police officer", "interior ministry")):
        summary = "Ichki ishlar yoki maxsus xodimlar aniqlandi."
    elif any(term in evidence for term in ("military uniform", "camouflage uniform", "camouflage", "dress uniform", "formal uniform", "epaulettes", "medals", "service insignia", "service cap")):
        summary = "Harbiy xodim aniqlandi: forma, pogon, yulduz yoki xizmat nishoni ko‘rindi."
    elif any(term in evidence for term in ("armed soldier", "armed soldiers", "soldier")):
        summary = f"Asosiy harbiy {kind} aniqlandi: qurollangan xodimlar ko‘rindi."
    else:
        summary = "Harbiy belgi aniqlandi."
    # Inglizcha model javobini foydalanuvchiga ko'rsatmaymiz.
    return True, "Harbiy", summary, summary
    verdict = _vision(images, keywords, text)
    relevant = bool(verdict.get("relevant"))
    detected = str(verdict.get("detected") or "").strip()
    topic = detected or str(verdict.get("topic") or "AI media").strip()
    summary = str(verdict.get("summary") or "").strip()
    placeholder_parts = ("mavzu", "namuna", "o'zbekcha qisqa", "o‘zbekcha qisqa", "1 gaplik", "aniq ko'rilgan", "aniq ko‘rilgan", "topilgan aniq", "mos kalit", "bo'sh", "bo‘sh")
    def is_placeholder(value):
        value = value.lower()
        return any(part in value for part in placeholder_parts)
    # Vision modeli faqat aniq ko'rgan harbiy belgini aytsa natija chiqariladi.
    # Namunaviy yoki bo'sh javob hech qachon "harbiy" deb qabul qilinmaydi.
    visual_terms = ("harbiy forma", "askar", "qurol", "tank", "zirhli", "harbiy samolyot", "harbiy texnika", "mudofaa vazirligi", "ichki ishlar", "iiv", "politsiya", "police", "military uniform", "soldier", "weapon", "gun", "rifle", "armored", "armed forces", "military vehicle", "defense ministry", "interior ministry", "военная форма", "солдат", "оруж", "танк", "полиция", "мвд", "министерство обороны")
    evidence = (detected + " " + summary).lower()
    has_visual_evidence = bool(detected) and not is_placeholder(detected) and any(term in evidence for term in visual_terms)
    if not relevant or not has_visual_evidence:
        return False, None, text[:1200], "Aniq mos belgi topilmadi."
    if is_placeholder(topic):
        topic = detected
    detected_lower = detected.lower()
    weapon_terms = ("qurol", "weapon", "gun", "rifle", "оруж")
    vehicle_terms = ("tank", "zirhli", "armored", "танк")
    soldier_terms = ("askar", "harbiy forma", "uniform", "soldier", "солдат", "форма", "kamuflyaj", "camouflage")
    kind = "rasm" if job["media_type"] == "image" else "video" if job["media_type"] == "video" else "audio"
    if any(term in detected_lower for term in weapon_terms):
        summary = "Harbiy qurol aniqlandi."
    elif any(term in detected_lower for term in vehicle_terms):
        summary = "Harbiy texnika aniqlandi."
    elif "mudofaa vazirligi" in detected_lower or "defense ministry" in detected_lower or "министерство обороны" in detected_lower:
        summary = "Mudofaa vazirligi belgisi yoki xabari aniqlandi."
    elif "ichki ishlar" in detected_lower or "iiv" in detected_lower or "politsiya" in detected_lower or "police" in detected_lower or "мвд" in detected_lower or "полиция" in detected_lower:
        summary = "Ichki ishlar xodimi yoki belgisi aniqlandi."
    elif any(term in detected_lower for term in soldier_terms):
        summary = f"Asosiy harbiy {kind} aniqlandi: {detected}."
    elif not summary or is_placeholder(summary):
        summary = "Harbiy belgi aniqlandi: " + detected
    return relevant, topic, text[:1200], summary


def _process_one():
    conn = _db()
    # Eski navbat qayta ishga tushganda chiqmasin — faqat yangi media olinadi.
    current_time = datetime.now(timezone.utc).isoformat()
    job = conn.execute("SELECT * FROM media_jobs WHERE status='queued' AND (retry_at IS NULL OR retry_at<=?) ORDER BY id LIMIT 1", (current_time,)).fetchone()
    if not job:
        conn.close()
        return False
    attempts = int(job["attempts"] or 0) + 1
    conn.execute("UPDATE media_jobs SET status='processing',attempts=?,retry_at=NULL WHERE id=?", (attempts, job["id"]))
    keywords = [row["value"].lower().strip() for row in conn.execute("SELECT value FROM keywords").fetchall()]
    conn.commit()
    conn.close()
    try:
        relevant, topic, content, summary = _analyze(job, keywords)
        conn = _db()
        # Tahlil davomida original post o'chirilgan bo'lishi mumkin. Bunday
        # holda natijani qaytadan bazaga kiritmasdan to'xtaymiz.
        active_job = conn.execute("SELECT id FROM media_jobs WHERE id=?", (job["id"],)).fetchone()
        if not active_job:
            conn.close()
            state["last_message"] = "O'chirilgan postning AI tahlili bekor qilindi."
            return True
        result_id = None
        if relevant:
            url_lower = (job["url"] or "").lower()
            if "instagram.com" in url_lower:
                result_platform, alert_platform = "instagram", "Instagram / AI media"
            elif "facebook.com" in url_lower:
                result_platform, alert_platform = "facebook", "Facebook / AI media"
            elif "youtube.com" in url_lower or "youtu.be" in url_lower:
                result_platform, alert_platform = "youtube", "YouTube / AI media"
            else:
                result_platform, alert_platform = "telegram", "Telegram / AI media"
            media_labels = {"image": "Rasm", "video": "Video", "audio": "Audio"}
            media_label = media_labels.get(job["media_type"], "Media")
            existing = conn.execute("SELECT id FROM results WHERE url=?", (job["url"],)).fetchone() if job["url"] else None
            if existing:
                result_id = existing["id"]
            else:
                cursor = conn.execute("INSERT INTO results(platform,source_name,keyword,title,content,url,sentiment,published_at,created_at,ai_summary) VALUES(?,?,?,?,?,?,?,?,?,?)", (result_platform, job["source_name"], topic or media_label, f"AI {media_label.lower()} tahlili", content or summary, job["url"], "neutral", job["published_at"], datetime.now(timezone.utc).isoformat(), summary))
                result_id = cursor.lastrowid
        elif job["media_type"] in {"audio", "video"}:
            # Kalit topilmagan aynan audio/video nutqini lokal logga yozamiz.
            # Bu faqat tashxis uchun: keyingi aniqlik sozlamasi real nutqqa
            # qarab tuzatiladi, dashboardga esa keraksiz natija chiqmaydi.
            logger.info("AI %s kalit topmadi (job=%s): %r", job["media_type"], job["id"], (content or "")[:500])
        conn.execute("UPDATE media_jobs SET status='done',result_id=?,error=NULL,retry_at=NULL WHERE id=?", (result_id, job["id"]))
        conn.commit(); conn.close()
        if relevant:
            send_notification(alert_platform, job["source_name"], topic or "AI tahlil", summary, job["url"] or "")
        state["processed"] += 1
        state["last_message"] = "AI media tahlili ishlayapti."
    except Exception as exc:
        max_attempts = max(1, int(os.getenv("MEDIA_MAX_ATTEMPTS", "3")))
        error = str(exc)[:300]
        conn = _db()
        if attempts < max_attempts:
            # Tarmoq/Ollama vaqtincha ishlamasa, navbat 1/2/3 daqiqadan keyin qayta urinadi.
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=60 * attempts)).isoformat()
            conn.execute("UPDATE media_jobs SET status='queued',retry_at=?,error=? WHERE id=?", (retry_at, error, job["id"]))
            state["last_message"] = f"AI vaqtincha xato berdi; {attempts}-qayta urinish rejalashtirildi."
        else:
            conn.execute("UPDATE media_jobs SET status='failed',error=? WHERE id=?", (error, job["id"]))
            state["last_message"] = error
        conn.commit(); conn.close()
    return True


def _worker():
    state["running"] = True
    while True:
        try:
            if not _process_one():
                time.sleep(5)
        except Exception:
            time.sleep(5)


def start_media_worker():
    global _started
    if _started:
        return
    _started = True
    # Faqat yangi media tahlil qilinadi; qayta ishga tushganda eski postlar chiqmaydi.
    conn = _db()
    # Dastur to'xtaganida "processing" holatida qolgan yangi video qayta
    # navbatga tushadi. Oldingi postlar esa "ignored" holatida qoladi.
    conn.execute("UPDATE media_jobs SET status='queued', error=NULL, retry_at=NULL WHERE status='processing'")
    # Filtr qoidasi yangilanganda kutishga qo'yilgan so'nggi media yangi
    # dastur ishga tushishi bilan to'g'ri qoida asosida qayta tekshiriladi.
    conn.execute("UPDATE media_jobs SET status='queued', attempts=0, error=NULL, retry_at=NULL WHERE status='waiting'")
    conn.commit()
    conn.close()
    threading.Thread(target=_worker, daemon=True).start()
