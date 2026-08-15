"""Qwen3-VL 8B ni lokal Ollama xizmatiga yuklash uchun yordamchi skript."""

import json
from urllib.request import Request, urlopen


def installed_models():
    with urlopen("http://127.0.0.1:11434/api/tags", timeout=10) as response:
        return {item.get("name", "").lower() for item in json.load(response).get("models", [])}


if "qwen3-vl:8b" in installed_models():
    print("Qwen3-VL 8B avvaldan o'rnatilgan.", flush=True)
else:
    request = Request(
        "http://127.0.0.1:11434/api/pull",
        data=json.dumps({"name": "qwen3-vl:8b", "stream": True}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=7200) as response:
        for line in response:
            payload = json.loads(line.decode("utf-8"))
            status = payload.get("status", "")
            total = payload.get("total") or 0
            completed = payload.get("completed") or 0
            if total:
                print(f"{status}: {completed * 100 // total}%", flush=True)
            elif status:
                print(status, flush=True)
    print("Qwen3-VL 8B muvaffaqiyatli o'rnatildi.", flush=True)
