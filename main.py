"""
Telegram outreach bot.

Architecture:
  * python-telegram-bot -> the bot you talk to (send messages, usernames, confirm).
  * Telethon user client -> actually sends the DMs
    (a bot cannot message users who never started it, so delivery
    goes through your own account).

Flow (DM with your bot):
  1. /new     - start a campaign
  2. send one or more messages of ANY type (text, photo, video, file...)
  3. /done    - stop collecting messages
  4. send the username list (newline / comma / space separated)
  5. press "Confirm & send" -> all messages are forwarded to each user
     at once, then a SEND_DELAY pause before the next user

Setup:
  1. cp .env.example .env  and fill it in
  2. pip install -r requirements.txt
  3. python main.py   (first run asks for your Telegram login code)
"""

import asyncio
import os
import re
import sys
import time
import traceback

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PeerIdInvalidError,
    UserIsBlockedError,
    UserPrivacyRestrictedError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

# --- your Telegram user account (sends the DMs) ---
API_ID = int(os.environ["API_ID"])         # https://my.telegram.org/apps
API_HASH = os.environ["API_HASH"]
PHONE = os.environ.get("PHONE")            # used for the first login prompt

# --- the bot you talk to ---
BOT_TOKEN = os.environ["BOT_TOKEN"]        # from @BotFather
BOT_ID = int(BOT_TOKEN.split(":", 1)[0])   # numeric id is the token prefix
OWNER_ID = int(os.environ["OWNER_ID"])     # your numeric id (@userinfobot)

SEND_DELAY = float(os.getenv("SEND_DELAY", "5"))      # seconds between sends
FLOOD_EXTRA_WAIT = int(os.getenv("FLOOD_EXTRA_WAIT", "5"))
SESSION_NAME = os.getenv("SESSION_NAME", "outreach_session")

tg_user = TelegramClient(SESSION_NAME, API_ID, API_HASH)
bot_peer = None  # resolved bot entity, set in main()

# ------------------------------------------------------------- campaign state

STAGE_MESSAGES = "messages"      # collecting the message array
STAGE_USERNAMES = "usernames"    # waiting for the username list
STAGE_CONFIRM = "confirm"        # waiting for the Confirm button
STAGE_SENDING = "sending"

campaigns: dict[int, dict] = {}  # chat_id -> campaign


def new_campaign() -> dict:
    return {"stage": STAGE_MESSAGES, "messages": [], "usernames": [], "task": None}


def is_owner(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


def parse_usernames(text: str) -> list[str]:
    parts = re.split(r"[\s,;]+", text.strip())
    seen, out = set(), []
    for p in parts:
        u = p.lstrip("@").lower()
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


# ------------------------------------------------------------------ handlers

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    await update.message.reply_text(
        "Outreach bot.\n"
        "/new - start a campaign (send messages -> /done -> usernames -> confirm)\n"
        "/cancel - abort the current campaign\n"
        "/status - show campaign state"
    )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    chat_id = update.effective_chat.id
    camp = campaigns.get(chat_id)
    if camp and camp["stage"] == STAGE_SENDING:
        await update.message.reply_text("A campaign is still sending. /cancel it first.")
        return
    campaigns[chat_id] = new_campaign()
    await update.message.reply_text(
        "Send me the message(s) to deliver - one Telegram message per item.\n"
        "When finished, send /done."
    )


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    camp = campaigns.get(update.effective_chat.id)
    if not camp or camp["stage"] != STAGE_MESSAGES:
        await update.message.reply_text("Nothing to finish. Start with /new.")
        return
    if not camp["messages"]:
        await update.message.reply_text("No messages yet. Send some first, or /cancel.")
        return
    camp["stage"] = STAGE_USERNAMES
    await update.message.reply_text(
        f"Got {len(camp['messages'])} message(s). "
        "Now send the username list (newline, comma or space separated)."
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    camp = campaigns.pop(update.effective_chat.id, None)
    if camp and camp.get("task"):
        camp["task"].cancel()
    await update.message.reply_text("Campaign cancelled.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    camp = campaigns.get(update.effective_chat.id)
    if not camp:
        await update.message.reply_text("No active campaign.")
        return
    await update.message.reply_text(
        f"stage={camp['stage']} messages={len(camp['messages'])} "
        f"usernames={len(camp['usernames'])}"
    )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    chat_id = update.effective_chat.id
    camp = campaigns.get(chat_id)
    text = update.message.text or ""

    if not camp:
        await update.message.reply_text("Start a campaign with /new first.")
        return

    if camp["stage"] == STAGE_MESSAGES:
        msg = update.message
        # Bot API message ids are a different namespace than the MTProto
        # ids the user client sees, so we can't store msg.message_id.
        # Instead, find the newest outgoing message in the bot chat (from
        # the user account's side) that isn't saved yet - the update and
        # the MTProto message arrive essentially simultaneously.
        try:
            recent = await tg_user.get_messages(bot_peer, limit=10)
            recent = [m for m in recent
                      if m and m.out and m.id not in camp["messages"]]
            if not recent:
                raise ValueError("no new outgoing message found in bot chat")
            mirror = recent[0]
        except Exception as e:
            print(f"[debug] mirror lookup failed: {e!r}", file=sys.stderr)
            await update.message.reply_text(
                f"Couldn't save this message ({type(e).__name__}). "
                "Send it again, or /cancel."
            )
            return
        camp["messages"].append(mirror.id)
        kind = "message" if msg.text else "media"
        print(f"[debug] saved {kind}: bot_msg_id={msg.message_id} "
              f"-> mtproto_id={mirror.id}", file=sys.stderr)
        await update.message.reply_text(
            f"Saved {kind} #{len(camp['messages'])}. Send more, or /done."
        )
    elif camp["stage"] == STAGE_USERNAMES:
        usernames = parse_usernames(text)
        if not usernames:
            await update.message.reply_text("Couldn't find any usernames. Try again.")
            return
        camp["usernames"] = usernames
        camp["stage"] = STAGE_CONFIRM

        total = len(usernames) * len(camp["messages"])
        eta_min = len(usernames) * SEND_DELAY / 60
        preview = "\n".join(f"  {i + 1}. @{u}" for i, u in enumerate(usernames[:20]))
        if len(usernames) > 20:
            preview += f"\n  ... and {len(usernames) - 20} more"

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm & send", callback_data="confirm"),
            InlineKeyboardButton("❌ Cancel", callback_data="cancel"),
        ]])
        await update.message.reply_text(
            f"Ready to send:\n"
            f"  {len(camp['messages'])} message(s) x {len(usernames)} user(s) "
            f"= {total} sends\n"
            f"  delay {SEND_DELAY:g}s -> ~{eta_min:.1f} min total\n\n"
            f"Recipients:\n{preview}",
            reply_markup=keyboard,
        )
    elif camp["stage"] == STAGE_CONFIRM:
        await update.message.reply_text("Use the Confirm / Cancel buttons, or /cancel.")
    else:
        await update.message.reply_text("Campaign is sending. /status or /cancel.")


async def on_confirm_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_owner(update):
        return
    await query.answer()
    chat_id = query.message.chat_id
    camp = campaigns.get(chat_id)

    if query.data == "cancel":
        campaigns.pop(chat_id, None)
        await query.edit_message_text("Cancelled.")
        return

    if not camp or camp["stage"] != STAGE_CONFIRM:
        await query.edit_message_text("No campaign waiting for confirmation.")
        return

    camp["stage"] = STAGE_SENDING
    await query.edit_message_text("Sending started...")
    camp["task"] = asyncio.create_task(run_campaign(chat_id, camp, query.message))


# ------------------------------------------------------------------- sending

async def run_campaign(chat_id: int, camp: dict, status_msg):
    msg_ids, usernames = camp["messages"], camp["usernames"]
    n_msgs = len(msg_ids)
    total = len(usernames) * n_msgs

    sent = failed = 0
    failures: dict[str, str] = {}
    last_edit = 0.0
    print(f"[debug] campaign: msg_ids={msg_ids} usernames={usernames} "
          f"bot_peer={bot_peer!r}", file=sys.stderr)

    async def try_send(uname) -> None:
        # drop_author -> sent as a copy, no "Forwarded from" header
        await tg_user.forward_messages(uname, msg_ids, from_peer=bot_peer,
                                       drop_author=True)

    try:
        for uname in usernames:
            try:
                await try_send(uname)
                sent += n_msgs
                print(f"[debug] forwarded to @{uname}: OK", file=sys.stderr)
            except FloodWaitError as e:
                wait = e.seconds + FLOOD_EXTRA_WAIT
                await status_msg.edit_text(f"Flood wait: sleeping {wait}s...")
                await asyncio.sleep(wait)
                try:
                    await try_send(uname)
                    sent += n_msgs
                    print(f"[debug] forwarded to @{uname}: OK (after flood wait)",
                          file=sys.stderr)
                except Exception as e2:
                    failed += n_msgs
                    failures[f"@{uname}"] = f"{type(e2).__name__}: {e2}"
                    print(f"[debug] forwarded to @{uname}: FAILED (retry)",
                          file=sys.stderr)
                    traceback.print_exc()
            except (UserIsBlockedError, PeerIdInvalidError,
                    UserPrivacyRestrictedError, UsernameNotOccupiedError,
                    UsernameInvalidError, ValueError) as e:
                failed += n_msgs
                failures[f"@{uname}"] = f"{type(e).__name__}: {e}"
                print(f"[debug] forwarded to @{uname}: FAILED", file=sys.stderr)
                traceback.print_exc()
            except Exception as e:
                failed += n_msgs
                failures[f"@{uname}"] = f"{type(e).__name__}: {e}"
                print(f"[debug] forwarded to @{uname}: FAILED", file=sys.stderr)
                traceback.print_exc()

            # progress update, throttled to ~1 edit per 4s
            now = time.monotonic()
            if now - last_edit > 4:
                last_edit = now
                try:
                    await status_msg.edit_text(
                        f"Sending... {sent + failed}/{total} "
                        f"(ok={sent} failed={failed})"
                    )
                except Exception:
                    pass

            await asyncio.sleep(SEND_DELAY)
    except asyncio.CancelledError:
        await status_msg.edit_text(
            f"Cancelled mid-run. ok={sent} failed={failed} of {total}"
        )
        raise

    report = f"Done. ok={sent} failed={failed} of {total}"
    if failures:
        lines = "\n".join(f"  {u}: {err}" for u, err in list(failures.items())[:20])
        report += f"\nFailures:\n{lines}"
    await status_msg.edit_text(report)
    campaigns.pop(chat_id, None)


# ---------------------------------------------------------------------- main

async def main():
    global bot_peer
    await tg_user.start(phone=PHONE)
    me = await tg_user.get_me()
    print(f"User client logged in as {me.first_name} (@{me.username})")

    # resolve the bot peer once so forward_messages(from_peer=...) works
    bot_peer = await tg_user.get_entity(BOT_ID)
    print(f"Bot peer resolved: id={BOT_ID}")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_confirm_button))
    app.add_handler(MessageHandler(~filters.COMMAND, on_message))

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    print(f"Bot polling. Only account id {OWNER_ID} can use it.")

    try:
        await asyncio.Event().wait()  # run forever
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await tg_user.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
