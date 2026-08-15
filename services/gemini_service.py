import os
from functools import lru_cache
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[1]


def _key():
    load_dotenv(BASE_DIR / ".env")
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY .env faylida to‘ldirilmagan.")
    return key


@lru_cache(maxsize=1)
def _model(key):
    """Kalit uchun mavjud bo‘lgan text modelini avtomatik tanlash."""
    response = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"key": key}, timeout=30)
    response.raise_for_status()
    models = response.json().get("models", [])
    available = {item.get("name", ""): item for item in models}
    for name in ("models/gemini-3.5-flash", "models/gemini-3.1-flash-lite", "models/gemini-2.5-flash"):
        if name in available and "generateContent" in available[name].get("supportedGenerationMethods", []):
            return name
    for name, item in available.items():
        if "generateContent" in item.get("supportedGenerationMethods", []) and "flash" in name:
            return name
    raise RuntimeError("Bu Gemini API kaliti uchun matn modeli topilmadi.")


def _request(payload):
    key = _key()
    model = _model(key)
    response = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/{model}:generateContent",
        params={"key": key}, json=payload, timeout=60,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        if response.status_code == 429:
            raise RuntimeError("Gemini quota limiti tugagan. Google AI Studio’da Usage/Billing bo‘limini tekshiring.") from exc
        try:
            message = response.json().get("error", {}).get("message", "Gemini API xatosi")
        except ValueError:
            message = "Gemini API xatosi"
        raise RuntimeError(message) from exc
    data = response.json()
    candidates = data.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini javob qaytarmadi.")
    text = "".join(part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []))
    return text, candidates[0].get("groundingMetadata", {})


def analyze_post(title, content, platform):
    prompt = f"""Quyidagi {platform} postini o‘zbek tilida 2-3 gap bilan tahlil qil.
Mavzu, asosiy xabar va kayfiyatini ayt. Hech qanday ma’lumotni to‘qib chiqma.

Sarlavha: {title}
Post: {content}"""
    text, _ = _request({"contents": [{"parts": [{"text": prompt}]}]})
    return text


def translate_title_to_uzbek(title):
    """Xabar sarlavhasini qisqa va tabiiy o'zbekchaga aylantiradi.

    Tarjima xizmati vaqtincha ishlamasa, chaqiruvchi original sarlavhani
    ko'rsatishi mumkinligi uchun xatoni shu yerda yashirmaymiz.
    """
    title = (title or "").strip()
    if not title:
        return ""
    prompt = (
        "Quyidagi yangilik sarlavhasini faqat o'zbek tiliga qisqa, aniq qilib "
        "tarjima qil. Izoh, emoji, qo'shimcha fakt yoki tahlil yozma.\n\n"
        f"Sarlavha: {title}"
    )
    text, _ = _request({"contents": [{"parts": [{"text": prompt}]}]})
    return " ".join(text.strip().split())


def web_search(query):
    prompt = f"""Internetdan quyidagi savol bo‘yicha qisqa, aniq o‘zbekcha javob tayyorla: {query}
Muhim faktlarni punktlar bilan yoz va manbalarni ko‘rsat."""
    text, grounding = _request({
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
    })
    sources = []
    for item in grounding.get("groundingChunks", []):
        web = item.get("web", {})
        if web.get("uri"):
            sources.append({"title": web.get("title", web["uri"]), "uri": web["uri"]})
    return text, sources
