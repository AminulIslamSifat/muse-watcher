"""Log in to Telegram and create a session file. Nothing else.

Run:  python3 login.py [session_name]
Then type the login code Telegram sends to your phone.
The .session file is written to the current directory.
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv("/home/sifat/hdd/projects/tg-vault/.env")

session = sys.argv[1] if len(sys.argv) > 1 else "uploader"
api_id = int(os.getenv("API_ID"))
api_hash = os.getenv("API_HASH")
phone = os.getenv("PHONE")


async def main() -> None:
    client = TelegramClient(session, api_id, api_hash)
    await client.start()  # prompts for the phone number
    me = await client.get_me()
    print(f"Logged in as {me.first_name} ({me.phone or me.username})")
    print(f"Session saved to: {os.path.abspath(session + '.session')}")
    await client.disconnect()


asyncio.run(main())
