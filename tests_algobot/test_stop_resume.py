"""STOP: no new calls until RESUME."""

import asyncio
import datetime as dt
import sys
import types

import pytest

from algobot.signal_parser import parse_command
from algobot.store import Status
from tests_algobot.test_algobot import TODAY, make, run, settings  # noqa: F401
from tests_algobot.test_exit_message import LOT, _clock, clock, env  # noqa: F401
from tests_algobot.test_avoid_mistake_entry import CE, PE, SX, bot  # noqa: F401


@pytest.mark.parametrize("text", ["STOP", "stop", " Stop. ", "Stop trading", "stop the bot", "Please stop trading", "Stop trading for today", "STOP!!"])
def test_stop_wordings(text):
    assert parse_command(text) == "STOP"


@pytest.mark.parametrize("text", ["RESUME", "resume.", "Resume"])
def test_resume_wordings(text):
    assert parse_command(text) == "RESUME"


@pytest.mark.parametrize("text", ["Stop loss hit", "SL hit, stop", "Stoploss 140", "Don't stop", "Market may resume upward", "Holding Follow SL",
                                  "Stop at 140", "Nifty stop", CE, "", None])
def test_not_commands(text):
    assert parse_command(text) is None


def cmd(bot, text):
    async def go():
        r = await bot.mgr.handle_command(text)
        await asyncio.sleep(0)
        return r
    return run(go())


def test_stop_ignores_new_calls_until_resume(bot):
    assert cmd(bot, "STOP") and "TRADING STOPPED" in bot.sent[-1]
    assert bot.post(CE) is None and not bot.fake.placed and "CALL IGNORED" in bot.sent[-1] and "you stopped trading" in bot.sent[-1]
    assert cmd(bot, "RESUME") and "Taking new calls again" in bot.sent[-1]
    assert bot.post(PE).status == Status.ENTRY_PENDING and len(bot.fake.placed) == 1
    assert [r[0] for r in bot.mgr.store.db.query("select decision from signals order by id")] == ["STOPPED", "TRADED"]


def test_waiting_orders_are_cancelled_and_bought_call_is_kept(bot):
    ce, pe = bot.post(CE), bot.post(PE); bot.fillup(ce, 161)
    cmd(bot, "Stop trading")
    assert bot.st(ce, pe) == [Status.PROTECTED, Status.SKIPPED] and not bot.fake.sells() and not bot.fake.deleted
    assert "Waiting orders cancelled: NIFTY 25500 PE" in bot.sent[-1] and "NOT sold, still open with SL and target: NIFTY 25650 CE" in bot.sent[-1]


def test_open_call_is_still_managed_while_stopped(bot):
    ce = bot.post(CE); bot.fillup(ce, 161); cmd(bot, "STOP")
    bot.fake.modify_gtt = lambda **k: None
    bot.post(CE.replace("140", "145"))
    assert bot.get(ce).stoploss == 145
    bot.post("Risky Exit")
    assert bot.st(ce) == [Status.EXITING]


def test_stop_and_resume_in_the_channel(bot):
    bot.post("STOP"); assert bot.mgr.stopped_by_user() and bot.post(CE) is None
    bot.post("RESUME"); assert not bot.mgr.stopped_by_user() and bot.post(CE) is not None


def test_resume_in_channel_can_be_switched_off_but_stop_always_works(bot):
    bot.s.resume_in_channel = False
    bot.post("STOP"); bot.post("RESUME")
    assert bot.mgr.stopped_by_user()
    cmd(bot, "RESUME"); assert not bot.mgr.stopped_by_user()


def test_twice_is_harmless(bot):
    cmd(bot, "RESUME"); assert "isn't stopped" in bot.sent[-1]
    cmd(bot, "STOP"); cmd(bot, "STOP")
    assert "ALREADY STOPPED" in bot.sent[-1] and len(bot.mgr.store.db.query("select 1 from trading_switch")) == 1


def test_stays_stopped_after_restart_and_next_day(bot):
    cmd(bot, "STOP")
    again = make(bot.s, bot.fake)
    bot.clock.now += dt.timedelta(days=1)
    assert again.stopped_by_user() and run(again.handle_message(CE, "c:500")) is None and not bot.fake.placed


def test_stop_while_a_call_is_being_placed(bot):
    async def go():
        await asyncio.gather(bot.mgr.handle_message(CE, "c:1"), bot.mgr.handle_command("STOP"), bot.mgr.handle_message(PE, "c:2"))
    run(go())
    assert not [t for t in bot.mgr.store.active() if t.status == Status.ENTRY_PENDING]
    assert all(o["status"] in ("CANCELLED",) for o in bot.fake.order_state.values())


# ------------------------------------------------------------- sent while the bot was off
def catch_up(bot, *messages):
    async def history(since):
        return [m for m in messages if m[0] > since]
    run(bot.mgr.catch_up_commands(history))


def test_command_sent_while_off_is_obeyed(bot):
    ago = lambda h: (bot.clock.now - dt.timedelta(hours=h)).astimezone(dt.timezone.utc)     # Telegram uses UTC
    catch_up(bot, (ago(9), "STOP", "Saved Messages"), (ago(8), "buy milk", "Saved Messages"))
    assert bot.mgr.stopped_by_user() and bot.post(CE) is None


def test_only_the_latest_command_counts(bot):
    ago = lambda h: bot.clock.now - dt.timedelta(hours=h)
    catch_up(bot, (ago(9), "STOP", "Saved Messages"), (ago(2), "RESUME", "the channel"))
    assert not bot.mgr.stopped_by_user()
    catch_up(bot, (ago(3), "RESUME", "the channel"), (ago(2), "STOP", "the channel"))
    assert bot.mgr.stopped_by_user()


def test_an_old_command_is_not_repeated(bot):
    cmd(bot, "STOP"); bot.clock.now += dt.timedelta(minutes=5); cmd(bot, "RESUME")
    catch_up(bot, (bot.clock.now - dt.timedelta(minutes=5), "STOP", "Saved Messages"))
    assert not bot.mgr.stopped_by_user()


def test_history_error_is_reported_and_state_kept(bot):
    cmd(bot, "STOP")

    async def broken(since): raise ConnectionError("x")
    run(bot.mgr.catch_up_commands(broken))
    assert bot.mgr.stopped_by_user() and "Trading is STOPPED" in bot.sent[-1]


def test_listener_reads_commands_only_from_your_own_chat(monkeypatch):
    from algobot import telegram_source as src
    handlers, got, hist = [], [], {}
    old = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    msg = lambda d, t: types.SimpleNamespace(date=old + dt.timedelta(days=d), raw_text=t)

    class Client:
        def __init__(self, *a): pass
        async def start(self, phone=None): pass
        async def get_me(self): return types.SimpleNamespace(username="me", id=42)
        async def get_entity(self, ref): return types.SimpleNamespace(id=777, title="channel")
        def on(self, event): return lambda fn: handlers.append((event.chats, fn))
        async def iter_messages(self, chat, limit):
            for m in ([msg(3, "STOP"), msg(1, "old"), msg(0, "older")] if chat == "me" else [msg(2, "call")]):
                yield m
        async def run_until_disconnected(self):
            hist["found"] = await hist["fn"](old + dt.timedelta(days=1))
            for chats, fn in handlers:
                await fn(types.SimpleNamespace(raw_text="STOP", chat_id=1, id=5, message=types.SimpleNamespace(reply_to_msg_id=None)))
        async def disconnect(self): pass
    events = types.SimpleNamespace(NewMessage=lambda chats: types.SimpleNamespace(chats=chats))
    monkeypatch.setitem(sys.modules, "telethon", types.SimpleNamespace(TelegramClient=Client, events=events))
    s = types.SimpleNamespace(telegram_mode="user", telegram_session="s", telegram_api_id=1, telegram_api_hash="h",
                              telegram_phone=None, telegram_chats=["@x"], alert_chat=None)

    async def on_message(text, ref, reply): got.append("message")
    async def on_command(text): got.append(("command", text))
    run(src.run_listener(s, on_message, None, on_command, lambda fn: hist.__setitem__("fn", fn)))
    assert handlers[0][0][0].id == 777 and handlers[1][0] == 42 and got == ["message", ("command", "STOP")]
    assert [(m[1], m[2]) for m in hist["found"]] == [("STOP", "Saved Messages"), ("call", "the channel")]
