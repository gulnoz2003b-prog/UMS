# Universal Monitoring System (UMS)

Telegram, YouTube, Google, saytlar, Instagram va Facebook monitoringi uchun yagona Flask platforma.

## Ishga tushirish

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Brauzer: `http://127.0.0.1:5000`

## Barqaror ishlash

- Har ishga tushishda `backups/` ichiga baza nusxasi yaratiladi; oxirgi 14 ta nusxa saqlanadi.
- `logs/ums.log` loglari avtomatik aylantiriladi; disk to'lib ketmaydi.
- Media AI xatosida tizim 1, 2 va 3 daqiqalik oraliqda qayta urinadi.
- `WEBSITE_SCAN_SECONDS` va `YOUTUBE_SCAN_SECONDS` orqali manbalar soni oshganda tekshiruv oralig'ini sozlang.

## 500+ manba uchun server rejimi

Katta yuklamada PostgreSQL, Redis navbati va bir nechta worker bilan VPS kerak bo'ladi. Buning uchun serverdagi PostgreSQL bazasini yaratish hamda mavjud SQLite ma'lumotlarini ko'chirish talab qilinadi.

BoshlangвЂich login: `admin` / `admin123`. Ishlab chiqarishdan oldin ushbu parolni almashtiring.

`.env.example` faylidan `.env` yarating va API kalitlarini kiriting. API kalitlari ulanmaguncha interfeys, manbalar, kalit soвЂzlar, filter, CSV eksport, analitika va role-based login toвЂliq ishlaydi; tashqi platformalardan avtomatik xabar yuklash esa keyingi integratsiya qadamidir.

