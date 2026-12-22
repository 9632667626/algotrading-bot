"""'Risky Exit Now @ 160' from the channel."""

import asyncio
import datetime as dt

import pytest

from algobot import db as db_mod, premium_tracker as pt
from algobot.brokers import KiteBroker, PaperBroker
from algobot.db import PremiumRepository
from algobot.premium_tracker import PremiumTracker
from algobot.signal_parser import parse_exit, parse_signal
from algobot.store import Status
from tests_algobot.test_algobot import TODAY, FakeKite, _alerts, clock as _clock, make, row, run, settings  # noqa: F401

EXIT = "Risky Exit Now @ 160\n\nHolding Follow SL"
CE = "Nifty 25650CE\nGood Above @ 170\nSl : 150"
PE = "Nifty 25500PE\nGood Above @ 120\nSl : 100"
LOT = 65


@pytest.mark.parametrize("text,price", [
    (EXIT, 160), ("Risky Exit Now @ 260\n\nHolding Follow SL", 260), ("Risky Exit Now @160", 160), ("risky exit now 160.5", 160.5),
    ("Risky Exit", None), ("risky exit", None), ("RISKY EXIT!!", None), ("Exit", None), ("EXIT", None), ("Exit.", None),
    ("Risky", None), ("\u26a0\ufe0f Risky", None), ("Risky\nExit", None), ("Exit now", None), ("Exit now guys", None),
    ("Please exit", None), ("Guys exit immediately", None), ("Exit from this trade", None), ("Exit at cost", None),
    ("Risky now, holding follow SL", None), ("Risky Exit\n\nHolding Follow SL", None), ("Riskey exit @ 160", 160),
    ("Exit @ 1,160", 1160), ("Risky exit around 160", 160), ("All exit @ 160", 160), ("Exit CE", None),
    ("Nifty 25650CE\nGood Above @ 170\nSl : 150\n\nRisky Exit Now @ 160", 160),
])
def test_exit_messages_understood(text, price):
    e = parse_exit(text)
    assert e is not None and e.price == price


def test_exit_message_hints():
    e = parse_exit("Nifty 25650 CE Risky Exit Now @ 160")
    assert (e.underlying, e.strike, e.option_type, e.price) == ("NIFTY", 25650, "CE", 160)
    e = parse_exit("Exit 25650CE")
    assert (e.underlying, e.strike, e.option_type, e.price) == (None, 25650, "CE", None)
    assert parse_exit("Sensex exit").underlying == "SENSEX" and parse_exit("Exit PE").option_type == "PE"


@pytest.mark.parametrize("text", [
    "Don't exit now", "Don\u2019t exit", "Dont exit", "Do not exit", "No need to exit now, hold", "No exit now", "Not an exit",
    "Risky exit done @160", "Exit given at 180", "Target hit, exit plan later", "Those who took risky exit now relax",
    "Should we exit now?", "Exit?", "Exit if it breaks 150", "Exit below 150", "Will update exit", "Wait for exit message",
    "We exited at 180", "Already exit at 180", "Risky trade, small qty", "Risky call use less quantity", "Risky market today",
    "Risky call\nNifty 25650CE\nGood Above @ 170\nSl : 150", CE, "Holding Follow SL", "Target done", "Good morning", "", None,
])
def test_other_messages_are_not_exits(text):
    assert parse_exit(text) is None


@pytest.mark.parametrize("text", ["Risky Exit", "Exit", "Risky", "Risky Exit Now @ 260\n\nHolding Follow SL"])
def test_short_messages_sell_the_live_call(env, text):
    t = env.buy(CE, "c:1", 170)
    env.say(text, "c:2")
    assert len(env.fake.sells()) == 1 and env.get(t).status == Status.EXITING


@pytest.mark.parametrize("text", [
    "Small Qty ! Risky\n\nNifty 25650 pe\n\nGood Above @ 160\nSl : 140", "Small Qty ! Risky\n\nNifty 25700 pe\n\nGood Above @ 185\nSl : 165",
    "Small quantity \n\nNifty 25750Pe\n\nGood Above @ 210\n\nSl : 190", "Nifty 25700ce\n\nGood Above @ 138\n\nSl : 132",
])
def test_real_channel_calls_are_calls_not_exits(text):
    assert parse_signal(text) is not None and parse_exit(text) is None


@pytest.mark.parametrize("text", ["Small Qty ! Risky", "Risky\n\nNifty 25650 pe\n\nGood Abv 160", "Small Qty ! Risky\n\nNifty 25650 pe"])
def test_incomplete_risky_calls_never_sell(env, text):
    env.buy(CE, "c:1", 170); env.say(text, "c:2")
    assert not env.fake.sells()


def test_real_risky_call_then_exit(env):
    t = env.buy("Small Qty ! Risky\n\nNifty 25650 ce\n\nGood Above @ 170\nSl : 150", "c:1", 170)
    assert env.get(t).status == Status.PROTECTED
    env.say("Risky Exit", "c:2")
    assert len(env.fake.sells()) == 1


def test_new_call_marked_risky_is_bought_not_an_exit(env):
    ce = env.buy(CE, "c:1", 170)
    pe = env.say("Risky call, small qty\n" + PE, "c:2")
    assert pe.status == Status.ENTRY_PENDING and env.get(ce).status == Status.PROTECTED and not env.fake.sells()


@pytest.mark.parametrize("text", ["Don't exit, hold", "Exit if it breaks 150", "Risky market today", "We exited at 180"])
def test_unclear_message_alerts_but_does_not_sell(env, text):
    env.say(text, "c:0")
    assert not env.sent                                  # nothing live: no noise
    t = env.buy(CE, "c:1", 170)
    env.say(text, "c:2")
    assert not env.fake.sells() and env.get(t).status == Status.PROTECTED
    assert "CHECK THIS MESSAGE" in env.sent[-1] and "NOT sold" in env.sent[-1]


def test_ordinary_messages_make_no_noise(env):
    env.buy(CE, "c:1", 170); n = len(env.sent)
    env.say("Holding Follow SL", "c:2"); env.say("Good going", "c:3")
    assert len(env.sent) == n


def test_two_live_calls_and_only_ce_or_pe_in_the_message(env):
    env.buy(CE, "c:1", 170); env.buy(PE, "c:2", 120)
    env.say("Risky Exit", "c:3")
    assert not env.fake.sells() and "more than one call is running" in env.sent[-1]
    env.say("PE exit", "c:4")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["PE"]
    env.say("Exit 25650CE", "c:5")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["PE", "CE"]


def test_signal_parser_unchanged_by_exit_text():
    assert parse_signal(EXIT) is None


class ExitKite(FakeKite):
    def __init__(self):
        super().__init__()
        exp = TODAY + dt.timedelta(days=1)
        self.instrument_rows["NFO"] = [row("NIFTY", 25650, "CE", exp, lot=LOT, sym="CE"),
                                       row("NIFTY", 25500, "PE", exp, lot=LOT, sym="PE")]
        self.prices = {"CE": 165.0, "PE": 115.0}
        self.live, self.deleted, self.log = {}, [], []

    def ltp(self, keys):
        return {k: {"last_price": self.prices[k.split(":")[1]]} for k in ([keys] if isinstance(keys, str) else keys)}

    def quote(self, keys):
        return {k: {"last_price": self.prices[k.split(":")[1]], "ohlc": {}} for k in keys}

    def margins(self, seg): return {"net": 1e8}

    def place_order(self, **kw):
        self.log.append("SELL" if kw["transaction_type"] == "SELL" else "BUY")
        oid = super().place_order(**kw)
        self.order_state[oid]["quantity"] = kw["quantity"]
        if kw["order_type"] == "LIMIT":
            self.order_state[oid]["status"] = "OPEN"
        return oid

    def place_gtt(self, **kw):
        self.gtts.append(kw)
        gid = 500 + len(self.gtts)
        self.live[gid] = {"status": "active", "orders": []}
        return {"trigger_id": gid}

    def get_gtt(self, gid): return self.live[gid]

    def delete_gtt(self, gid):
        self.log.append("DELETE_GTT")
        if self.live[gid]["status"] != "active":
            raise RuntimeError("GTT is not active")
        self.live[gid]["status"] = "deleted"
        self.deleted.append(gid)

    def sells(self): return [p for p in self.placed if p["transaction_type"] == "SELL"]


@pytest.fixture
def clock(_clock, monkeypatch):
    monkeypatch.setattr(pt, "now_ist", lambda: _clock.now)
    monkeypatch.setattr(db_mod, "now_ist", lambda: _clock.now)
    return _clock


@pytest.fixture
def env(clock, settings):
    settings.lots_per_trade = 1
    e = type("E", (), {})()
    e.s, e.clock, e.fake = settings, clock, ExitKite()
    e.mgr = make(settings, e.fake)
    e.sent = _alerts(e.mgr)

    def say(text, ref, reply=None):
        async def go():
            r = await e.mgr.handle_message(text, ref, reply)
            await asyncio.sleep(0)
            return r
        return run(go())
    e.say = say

    def buy(text, ref, price):
        t = say(text, ref)
        e.fake.prices[t.tradingsymbol] = price
        for x in e.mgr._group(t):
            e.fake.fill(x.entry_order_id, x.quantity, price)
        run(e.mgr._check_entries())
        assert e.get(t).status == Status.PROTECTED
        return t
    e.get = lambda t: e.mgr.store.trades[t.id]
    e.buy = buy
    return e


@pytest.mark.parametrize("message", [EXIT, "Risky Exit Now @160"])
def test_users_messages_sell_at_current_price(env, message):
    t = env.buy(CE, "c:1", 170)
    env.fake.prices["CE"] = 159
    env.say(message, "c:2")
    assert env.fake.log[-2:] == ["DELETE_GTT", "SELL"]                    # never both active
    sell = env.fake.sells()[0]
    assert sell["quantity"] == LOT and sell["price"] == 157 and sell["order_type"] == "LIMIT"
    assert env.get(t).status == Status.EXITING
    env.fake.fill(env.get(t).exit_order_id, LOT, 158.8)
    run(env.mgr._check_exits()); run(asyncio.sleep(0))
    done = env.get(t)
    assert done.status == Status.CLOSED and done.exit_reason == "EXIT_MESSAGE" and done.pnl_points == -11.2
    assert any("Selling NIFTY 25650 CE" in m for m in env.sent)
    assert any("EXITED ON CHANNEL MESSAGE" in m for m in env.sent)
    env.say("Risky Exit Now @160", "c:3")
    assert len(env.fake.sells()) == 1                                    # a repeat never sells again


def test_no_trade_running(env):
    env.say(EXIT, "c:1")
    assert not env.fake.placed and "No running trade" in env.sent[-1]


def test_switched_off(env):
    env.s.exit_on_message = False
    env.buy(CE, "c:1", 170); env.say(EXIT, "c:2")
    assert not env.fake.sells()


def test_waiting_entry_not_reached_is_left_alone(env):
    t = env.say(CE, "c:1"); env.say(EXIT, "c:2")
    assert env.get(t).status == Status.ENTRY_PENDING and not env.fake.cancelled


# ------------------------------------------------------------- the right call
def test_two_calls_running_sells_the_one_near_the_price(env):
    ce, pe = env.buy(CE, "c:1", 170), env.buy(PE, "c:2", 120)
    env.fake.prices.update(CE=161, PE=130)
    env.say(EXIT, "c:3")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["CE"]
    assert env.get(pe).status == Status.PROTECTED and env.get(ce).status == Status.EXITING


def test_two_calls_at_the_same_price_sells_nothing_and_alerts(env):
    ce, pe = env.buy(CE, "c:1", 170), env.buy(PE, "c:2", 120)
    env.fake.prices.update(CE=161, PE=159)
    env.say(EXIT, "c:3")
    assert not env.fake.sells() and not env.fake.deleted
    assert "NOT SOLD" in env.sent[-1] and "SL and target are still active" in env.sent[-1]


def test_one_live_call_is_always_the_one_sold(env):
    ce = env.buy(CE, "c:1", 170)
    pe = env.say(PE, "c:2")                                              # posted but not bought
    env.fake.prices["CE"] = 140                                          # far from the 160 in the message
    env.say(EXIT, "c:3")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["CE"] and env.fake.sells()[0]["price"] == 138
    assert env.get(ce).status == Status.EXITING and env.get(pe).status == Status.ENTRY_PENDING


def test_message_that_names_another_call_does_not_sell_ours(env):
    ce = env.buy(CE, "c:1", 170); env.say(PE, "c:2")
    env.say("Nifty 25500PE Risky Exit Now @ 118", "c:3")
    env.say("Risky Exit Now @ 118", "c:4", "c:2")                        # a reply to the PE call
    assert not env.fake.sells() and env.get(ce).status == Status.PROTECTED


def test_two_live_calls_none_near_the_price(env):
    env.buy(CE, "c:1", 170); env.buy(PE, "c:2", 120)
    env.say("Risky Exit Now @ 300", "c:3")
    assert not env.fake.sells() and "none is near 300" in env.sent[-1]


def test_reply_and_name_win_over_price(env):
    env.buy(CE, "c:1", 170); env.buy(PE, "c:2", 120)
    env.fake.prices.update(CE=160, PE=110)
    env.say(EXIT, "c:3", "c:2")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["PE"]
    env.say("Nifty 25650CE Exit now", "c:4")
    assert [p["tradingsymbol"] for p in env.fake.sells()] == ["PE", "CE"]


def test_other_channels_calls_are_not_touched(env):
    env.buy(CE, "other:1", 170); env.fake.prices["CE"] = 160
    env.say(EXIT, "c:2")
    assert not env.fake.sells()


# ------------------------------------------------------------- never twice, never without SL
def test_gtt_fired_at_the_same_moment_is_followed_not_doubled(env):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 150
    env.fake.add_order("900", "OPEN", sym="CE")
    gid = int(env.get(t).gtt_id)
    env.fake.live[gid] = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "900"}}}]}
    env.say(EXIT, "c:2")
    assert not env.fake.sells() and env.get(t).status == Status.EXITING and env.get(t).exit_order_id == "900"


def test_gtt_cannot_be_removed_keeps_sl_and_alerts(env):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    env.fake.delete_gtt = lambda gid: (_ for _ in ()).throw(TimeoutError("timeout"))
    env.say(EXIT, "c:2")
    assert not env.fake.sells() and env.get(t).status == Status.PROTECTED
    assert any("ACTION NEEDED" in m and "still in place" in m for m in env.sent)


def test_sell_rejected_puts_sl_back(env):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    real = env.fake.place_order

    def reject(**kw):
        if kw["transaction_type"] == "SELL":
            raise RuntimeError("RMS rejected")
        return real(**kw)
    env.fake.place_order = reject
    env.say(EXIT, "c:2")
    assert env.get(t).status == Status.PROTECTED and len(env.fake.gtts) == 2
    assert env.fake.gtts[1]["trigger_values"] == env.fake.gtts[0]["trigger_values"]
    run(env.mgr._check_gtts())
    assert env.get(t).status == Status.PROTECTED and any("put back" in m for m in env.sent)


def test_sell_timeout_but_accepted_is_tracked_not_repeated(env):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    real = env.fake.place_order

    def flaky(**kw):
        real(**kw)
        raise TimeoutError("read timed out")
    env.fake.place_order = flaky
    env.say(EXIT, "c:2")
    assert len(env.fake.sells()) == 1 and len(env.fake.gtts) == 1 and env.get(t).status == Status.EXITING


@pytest.mark.parametrize("how", ["sold", "selling"])
def test_already_sold_by_hand_in_kite_never_goes_short(env, how):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    if how == "sold":
        env.fake.net["CE"] = 0
    else:
        env.fake.add_order("900", "OPEN", sym="CE"); env.fake.order_state["900"]["quantity"] = LOT
    env.say(EXIT, "c:2")
    assert not env.fake.sells() and env.get(t).status == Status.NEEDS_REVIEW


def test_monitor_running_at_the_same_time(env):
    """The monitor polls the deleted GTT constantly while the exit is under way."""
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160

    async def go():
        async def poll():
            for _ in range(60):
                await env.mgr._check_gtts(); await asyncio.sleep(0)
        await asyncio.gather(poll(), env.mgr.handle_message(EXIT, "c:2"), poll())
    run(go())
    assert len(env.fake.sells()) == 1 and env.get(t).status == Status.EXITING


# ------------------------------------------------------------- partly bought, split, unfilled exit, paper
def test_partly_bought_cancels_rest_and_sells_what_was_bought(env):
    env.s.lots_per_trade = 3
    t = env.say(CE, "c:1")
    env.fake.fill(t.entry_order_id, 2 * LOT, 170, status="OPEN"); env.fake.prices["CE"] = 162
    env.say(EXIT, "c:2")
    assert env.fake.cancelled == [t.entry_order_id] and env.fake.sells()[0]["quantity"] == 2 * LOT


def test_entry_reached_but_nothing_bought_is_cancelled(env):
    t = env.say(CE, "c:1")
    env.fake.order_state[t.entry_order_id]["status"] = "OPEN"; env.fake.prices["CE"] = 175
    env.say(EXIT, "c:2")
    assert env.get(t).status == Status.NO_FILL and not env.fake.sells()


def test_split_call_sells_every_slice(env):
    env.s.lots_per_trade = 60
    env.s.overrides = {"NIFTY": {"max_lots_per_order": 27}}
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    env.say(EXIT, "c:2")
    assert sorted(p["quantity"] for p in env.fake.sells()) == [6 * LOT, 27 * LOT, 27 * LOT] and len(env.fake.deleted) == 3
    for x in env.mgr._group(env.get(t)):
        env.fake.fill(x.exit_order_id, x.quantity, 159)
    run(env.mgr._check_exits()); run(asyncio.sleep(0))
    assert len([m for m in env.sent if "EXITED ON CHANNEL MESSAGE" in m]) == 1


def test_exit_that_does_not_fill_is_chased(env):
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    env.say(EXIT, "c:2")
    env.fake.prices["CE"] = 150; env.clock.now += dt.timedelta(seconds=6)
    run(env.mgr._check_exits())
    assert env.fake.modified == [(env.get(t).exit_order_id, 149)]


def test_after_market_close_nothing_is_sent(env):
    env.buy(CE, "c:1", 170); env.clock.now = env.clock.now.replace(hour=15, minute=31)
    env.say(EXIT, "c:2")
    assert not env.fake.sells() and not env.fake.deleted and "closed" in env.sent[-1]


def test_paper_mode(env):
    env.s.trade_mode = "paper"
    market = KiteBroker.__new__(KiteBroker); market.kite = env.fake
    mgr = make(env.s, env.fake, broker=PaperBroker(market))
    t = run(mgr.handle_message(CE, "p:1")); env.fake.prices["CE"] = 170.5; run(mgr._check_entries())
    env.fake.prices["CE"] = 160
    run(mgr.handle_message(EXIT, "p:2")); run(mgr._check_gtts()); run(mgr._check_exits())
    done = mgr.store.trades[t.id]
    assert done.status == Status.CLOSED and done.exit_price == 160 and not env.fake.placed    # CMP, not 158


def test_premium_is_still_tracked_after_the_exit(env):
    tr = PremiumTracker(env.s, env.mgr.broker, env.mgr.resolver, env.mgr.store, PremiumRepository(env.mgr.store.db, "live"))
    t = env.buy(CE, "c:1", 170); run(tr.check())
    env.fake.prices["CE"] = 160; env.say(EXIT, "c:2")
    env.fake.fill(env.get(t).exit_order_id, LOT, 159); run(env.mgr._check_exits()); run(tr.check())
    env.fake.prices["CE"] = 210; run(tr.check())
    r = tr.repo.for_day(TODAY.isoformat())[0]
    assert r["status"] == "TRACKING" and r["highest_premium"] == 210 and r["points_missed"] == 51
    assert "exited at 159 on the channel's message" in r["summary"]
    assert [x["decision"] for x in env.mgr.store.db.query("select decision from signals order by id")] == ["TRADED", "EXIT_SIGNAL"]


def test_price_is_read_again_right_before_selling(env):
    env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    real = env.fake.delete_gtt

    def slow(gid):
        real(gid); env.fake.prices["CE"] = 156          # it dropped while the GTT was being removed
    env.fake.delete_gtt = slow
    env.say(EXIT, "c:2")
    assert env.fake.sells()[0]["price"] == 154


def test_buffer_zero_never_accepts_less_than_cmp(env):
    env.s.exit_message_buffer = 0
    env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    env.say(EXIT, "c:2")
    assert env.fake.sells()[0]["price"] == 160


def test_message_only_touches_trades_live_in_the_account(env):
    skipped = env.say(PE, "c:1")                          # posted, but not bought
    env.say(EXIT, "c:2")
    assert not env.fake.sells() and not env.fake.cancelled and env.get(skipped).status == Status.ENTRY_PENDING


def test_log_tells_the_whole_story(env, caplog):
    caplog.set_level("INFO")
    t = env.buy(CE, "c:1", 170); env.fake.prices["CE"] = 160
    env.say("Risky Exit", "c:2")
    env.fake.fill(env.get(t).exit_order_id, LOT, 159.8); run(env.mgr._check_exits())
    lines = [r.getMessage() for r in caplog.records if "[RISKY EXIT]" in r.getMessage()]
    assert len(lines) == 4
    assert "message received: 'Risky Exit'" in lines[0] and "Selling NIFTY 25650 CE" in lines[1]
    assert "sell order" in lines[2] and "65 qty, price now 160" in lines[2]
    assert "SOLD NIFTY 25650 CE: 65 qty, bought 170" in lines[3] and "sold 159.8" in lines[3]
    assert "because the channel said 'Risky Exit'" in lines[3]
    saved = env.mgr.store.db.query("select exit_reason, exit_message from trades where id=?", (t.id,))[0]
    assert tuple(saved) == ("EXIT_MESSAGE", "Risky Exit")


def test_log_when_not_sold(env, caplog):
    env.buy(CE, "c:1", 170); env.buy(PE, "c:2", 120)
    env.say("Risky Exit", "c:3"); env.say("Don't exit", "c:4")
    lines = [r.getMessage() for r in caplog.records if "[RISKY EXIT]" in r.getMessage()]
    assert any("NOT SOLD: the message has no price" in x for x in lines) and any("unclear message" in x for x in lines)


def test_normal_target_exit_has_no_risky_log(env, caplog):
    t = env.buy(CE, "c:1", 170)
    env.fake.add_order("900", "OPEN", sym="CE")
    env.fake.live[int(env.get(t).gtt_id)] = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "900"}}}]}
    run(env.mgr._check_gtts()); env.fake.fill("900", LOT, 180); run(env.mgr._check_exits())
    assert env.get(t).exit_reason == "TARGET" and "[RISKY EXIT]" not in caplog.text and env.get(t).exit_message is None
