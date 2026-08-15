import asyncio
import os
from pathlib import Path
from dotenv import load_dotenv
from telethon import TelegramClient

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

async def main():
    api_id, api_hash = os.getenv("TELEGRAM_API_ID"), os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        print("XATO: .env ichida TELEGRAM_API_ID va TELEGRAM_API_HASH ni to‘ldiring."); return
    async with TelegramClient(str(BASE_DIR / "instance" / "telegram_session"), int(api_id), api_hash) as client:
        await client.start(phone=lambda: input("Telefon raqamingiz (+998...): "))
        me = await client.get_me()
        print(f"Ulandi: {me.first_name}. Sessiya saqlandi.")

if __name__ == "__main__": asyncio.run(main())
