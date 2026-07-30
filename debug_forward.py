"""Standalone debug: verify the user client can see/forward bot-chat messages.

Run: .venv/bin/python debug_forward.py <target_username> [message_id]

Without message_id it lists the last 10 messages in the bot chat.
"""

import asyncio
import os
import sys
import traceback

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
PHONE = os.environ.get("PHONE")
BOT_TOKEN = os.environ["BOT_TOKEN"]
BOT_ID = int(BOT_TOKEN.split(":", 1)[0])
SESSION_NAME = os.getenv("SESSION_NAME", "outreach_session")


async def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "me"
    msg_id = int(sys.argv[2]) if len(sys.argv) > 2 else None

    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    await client.start(phone=PHONE)
    me = await client.get_me()
    print(f"logged in as {me.first_name} id={me.id}")

    # 1. resolve bot peer
    bot_peer = await client.get_entity(BOT_ID)
    print(f"bot peer: {bot_peer!r}")

    # 2. list last messages in the bot chat
    print("\nlast 10 messages in bot chat:")
    async for m in client.iter_messages(bot_peer, limit=10):
        kind = "text" if m.text else type(m.media).__name__ if m.media else "service?"
        preview = (m.text or "")[:40].replace("\n", " ")
        print(f"  id={m.id} out={m.out} {kind}: {preview!r}")

    if msg_id is None:
        print("\nre-run with a message id to test forwarding")
        await client.disconnect()
        return

    # 3. fetch by id
    m = await client.get_messages(bot_peer, ids=msg_id)
    print(f"\nget_messages({msg_id}) -> {m!r}")

    # 4. forward
    try:
        res = await client.forward_messages(target, msg_id, from_peer=bot_peer)
        print(f"FORWARD OK -> {res!r}")
    except Exception:
        print("FORWARD FAILED:")
        traceback.print_exc()

    await client.disconnect()


asyncio.run(main())
