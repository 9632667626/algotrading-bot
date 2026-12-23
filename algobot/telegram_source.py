"""Receive signal messages from Telegram.

TELEGRAM_MODE=user (default) - Telethon logs in as YOUR Telegram account, so it can
    read any channel/group you have joined, even ones you don't own. First run
    asks for the login code Telegram sends you; after that the .session file is reused.
TELEGRAM_MODE=bot - python-telegram-bot. Only works if your bot is an ADMIN of the
    channel (or a member of the group with privacy mode off).

TELEGRAM_CHANNEL_ID can be @username, a numeric ID like -1001234567890, or several
separated by commas.

Alerts (fills, exits, NEEDS_REVIEW) are sent to you on Telegram:
  user mode - to TELEGRAM_ALERT_CHAT, or your own "Saved Messages" if not set
  bot mode  - to TELEGRAM_ALERT_CHAT (your numeric chat id with the bot; send the bot /start first)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from .config import Settings

logger = logging.getLogger(__name__)

Handler = Callable[[str, object], Awaitable[object]]
NotifierSetter = Callable[[Callable[[str], Awaitable[None]]], None]


def _chat_ref(value: str):
    v = value.strip()
    if not v.lstrip("-").isdigit():
        return v
    n = int(v)
    # Channel/supergroup ids are -100xxxxxxxxxx. A positive 100... id is almost always the
    # same channel with the minus sign missing; Telethon would otherwise read it as a user.
    if n > 0 and v.startswith("100") and len(v) >= 13:
        n = -n
    return n


async def _resolve_chat(client, ref: str):
    """Find a chat by @username or numeric id. A fresh login has no cached chats, so if the
    first lookup fails, load your chat list (dialogs) once and try again."""
    target = _chat_ref(ref)
    try:
        return await client.get_entity(target)
    except ValueError:
        await client.get_dialogs()
        try:
            return await client.get_entity(target)
        except ValueError as exc:
            raise ValueError(
                f"Telegram chat {ref!r} not found. Use the channel's @username, or its id starting with -100, "
                "and make sure this Telegram account has joined the channel."
            ) from exc


async def run_user_listener(s: Settings, on_message: Handler, set_notifier: NotifierSetter | None = None,
                            on_command: Callable[[str], Awaitable[object]] | None = None,
                            set_history: Callable | None = None) -> None:
    try:
        from telethon import TelegramClient, events
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("telethon is not installed. Run: pip install telethon") from exc

    client = TelegramClient(s.telegram_session, s.telegram_api_id, s.telegram_api_hash)
    await client.start(phone=s.telegram_phone)
    me = await client.get_me()
    logger.info("Telegram: logged in as %s", getattr(me, "username", None) or me.id)

    chats = []
    for ref in s.telegram_chats:
        entity = await _resolve_chat(client, ref)
        chats.append(entity)
        logger.info("Telegram: listening to '%s' (id %s)", getattr(entity, "title", ref), entity.id)

    if set_history:
        async def history(since) -> list[tuple]:
            """Messages since then: your Saved Messages and the signal chats (for STOP / RESUME sent while off)."""
            out = []
            for chat, source in [("me", "Saved Messages")] + [(c, "the channel") for c in chats]:
                async for m in client.iter_messages(chat, limit=300):
                    if m.date <= since:
                        break
                    out.append((m.date, m.raw_text or "", source))
            return out
        set_history(history)                               # before the notifier: that one signals "connected"

    if set_notifier:
        alert_to = _chat_ref(s.alert_chat) if s.alert_chat else "me"

        async def notify(text: str) -> None:
            try:
                await client.send_message(alert_to, text)
            except Exception:
                logger.warning("Could not send Telegram alert", exc_info=True)
        set_notifier(notify)
        logger.info("Telegram alerts go to %s", "your Saved Messages" if alert_to == "me" else alert_to)

    @client.on(events.NewMessage(chats=chats))
    async def _new(event):
        text = event.raw_text or ""
        logger.info("Telegram message %s: %s", event.id, text.replace("\n", " | ")[:200])
        try:
            reply = event.message.reply_to_msg_id
            await on_message(text, f"{event.chat_id}:{event.id}", f"{event.chat_id}:{reply}" if reply else None)
        except Exception:
            logger.exception("Error while handling Telegram message %s", event.id)

    if on_command:
        @client.on(events.NewMessage(chats=me.id))         # your own Saved Messages, nobody else can write there
        async def _command(event):
            try:
                await on_command(event.raw_text or "")
            except Exception:
                logger.exception("Error while handling a command from Saved Messages")

    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


async def telegram_login(s: Settings) -> str:
    """One-time interactive Telegram login (asks for the code Telegram sends you) that creates
    the .session file. Run it once on a new machine: python run_bot.py --telegram-login"""
    from telethon import TelegramClient

    client = TelegramClient(s.telegram_session, s.telegram_api_id, s.telegram_api_hash)
    await client.start(phone=s.telegram_phone)
    me = await client.get_me()
    for ref in s.telegram_chats:
        entity = await _resolve_chat(client, ref)
        logger.info("Can read signal chat '%s' (id %s)", getattr(entity, "title", ref), entity.id)
    await client.disconnect()
    return getattr(me, "username", None) or str(me.id)


async def run_bot_listener(s: Settings, on_message: Handler, set_notifier: NotifierSetter | None = None) -> None:
    try:
        from telegram import Update
        from telegram.ext import Application, MessageHandler, filters
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("python-telegram-bot is not installed. Run: pip install python-telegram-bot") from exc

    ids = {int(c) for c in s.telegram_chats if c.lstrip("-").isdigit()}
    names = {c.lstrip("@").lower() for c in s.telegram_chats if not c.lstrip("-").isdigit()}

    async def _receive(update: Update, context) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        if chat.id not in ids and (chat.username or "").lower() not in names:
            logger.info("Ignoring message from chat %s (@%s)", chat.id, chat.username)
            return
        text = msg.text or msg.caption or ""
        logger.info("Telegram message %s: %s", msg.message_id, text.replace("\n", " | ")[:200])
        reply = msg.reply_to_message
        await on_message(text, f"{chat.id}:{msg.message_id}", f"{chat.id}:{reply.message_id}" if reply else None)

    app = Application.builder().token(s.telegram_bot_token).build()
    app.add_handler(MessageHandler(filters.ALL, _receive))
    async with app:
        me = await app.bot.get_me()
        logger.info("Telegram bot @%s started; it must be an admin of the signal channel", me.username)
        if set_notifier and s.alert_chat:
            async def notify(text: str) -> None:
                try:
                    await app.bot.send_message(chat_id=_chat_ref(s.alert_chat), text=text)
                except Exception:
                    logger.warning("Could not send Telegram alert", exc_info=True)
            set_notifier(notify)
        elif set_notifier:
            logger.warning("Bot mode: set TELEGRAM_ALERT_CHAT to receive alerts on Telegram")
        await app.start()
        await app.updater.start_polling(allowed_updates=["message", "channel_post"], drop_pending_updates=True)
        try:
            await asyncio.Event().wait()
        finally:
            await app.updater.stop()
            await app.stop()


async def run_listener(s: Settings, on_message: Handler, set_notifier: NotifierSetter | None = None,
                       on_command: Callable[[str], Awaitable[object]] | None = None,
                       set_history: Callable | None = None) -> None:
    if s.telegram_mode == "bot":
        await run_bot_listener(s, on_message, set_notifier)
    else:
        await run_user_listener(s, on_message, set_notifier, on_command, set_history)
