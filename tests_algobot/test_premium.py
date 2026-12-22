"""How far a call's premium went before its SL."""

import asyncio
import datetime as dt

import pytest

from algobot import db as db_mod, premium_tracker as pt
from algobot.brokers import KiteBroker, PaperBroker
from algobot.db import Database, PremiumRepository, Reports
from algobot.premium_tracker import PremiumTracker
from algobot.store import Status
from tests_algobot.test_algobot import TODAY, FakeKite, clock as _clock, make, row, run, settings  # noqa: F401

CALL = "Nifty 25650CE\nGood Above @ 170\nSl : 150"
LOT = 65


class OhlcKite(FakeKite):
    def __init__(self):
        super().__init__()
        self.instrument_rows["NFO"] = [row("NIFTY", 25650, "CE", TODAY + dt.timedelta(days=1), lot=LOT, sym="CE")]
        self.ltp_value, self.high, self.low = 165.0, 230.0, 120.0     # the day's range BEFORE the buy
        self.ohlc_calls = 0

    def ltp(self, keys):
        return {k: {"last_price": self.ltp_value} for k in ([keys] if isinstance(keys, str) else keys)}

    traded, candles = f"{TODAY} 10:00:00", None

    def quote(self, keys):
        self.ohlc_calls += 1
        return {k: {"last_price": self.ltp_value, "last_trade_time": self.traded,
                    "ohlc": {"high": self.high, "low": self.low}} for k in keys}

    def historical_data(self, token, start, end, interval):
        assert interval == "minute" and token == 1
        if self.candles is None:
            raise RuntimeError("no historical data")
        out = []
        for hhmm, o, h, low, c in self.candles:
            t = dt.datetime.combine(TODAY, dt.time.fromisoformat(hhmm))
            if start.replace(second=0) <= t <= end:
                out.append(dict(date=t, open=o, high=h, low=low, close=c))
        return out

    def move(self, price):
        self.ltp_value = price
        self.high, self.low = max(self.high, price), min(self.low, price)


@pytest.fixture
def clock(_clock, monkeypatch):
    monkeypatch.setattr(pt, "now_ist", lambda: _clock.now)
    monkeypatch.setattr(db_mod, "now_ist", lambda: _clock.now)
    return _clock


@pytest.fixture
def env(clock, settings):
    settings.lots_per_trade = 1
    fake = OhlcKite()
    mgr = make(settings, fake)
    repo = PremiumRepository(mgr.store.db, settings.trade_mode)
    e = type("E", (), {})()
    e.clock, e.s, e.fake, e.mgr, e.repo = clock, settings, fake, mgr, repo
    e.tracker = PremiumTracker(settings, mgr.broker, mgr.resolver, mgr.store, repo)

    def at(hhmm, price=None, check=True):
        h, m = map(int, hhmm.split(":"))
        clock.now = clock.now.replace(hour=h, minute=m, second=0)
        if price is not None:
            fake.move(price)
        if check:
            run(e.tracker.check())
    e.at = at

    def buy(price=170, hhmm="10:01"):
        t = run(mgr.handle_message(CALL, 1))
        at(hhmm, price, check=False)
        fake.fill(t.entry_order_id, t.quantity, price)
        run(mgr._check_entries())
        run(e.tracker.check())
        return mgr.store.trades[t.id]
    e.buy = buy

    def sell(t, price):
        fake.add_order("900", "OPEN", sym="CE")
        fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "900"}}}]}
        run(mgr._check_gtts())
        fake.fill("900", t.filled_quantity, price)
        run(mgr._check_exits())
        assert mgr.store.trades[t.id].status == Status.CLOSED
    e.sell = sell
    e.row = lambda: repo.for_day(TODAY.isoformat())[0]
    return e


def test_user_example_170_target_180_then_225_then_sl(env):
    env.fake.candles = []
    t = env.buy(170)
    assert env.row()["status"] == "TRACKING"
    env.at("10:05", 180); env.sell(t, 180); env.at("10:06")
    env.at("10:40", 225); env.at("11:00", 190); env.at("11:20", 148)
    r = env.row()
    assert r["status"] == "SL_HIT" and r["highest_premium"] == 225 and r["highest_points"] == 55
    assert (r["start_price"], r["stoploss"], r["target"], r["target_hit"]) == (170, 150, 180, "YES")
    assert (r["exit_price"], r["trade_points"], r["points_missed"], r["rupees_missed"]) == (180, 10, 45, 45 * LOT)
    assert r["highest_at"] == "10:40:00" and r["ended_at"] == "11:20:00" and r["call"] == "NIFTY 25650 CE"
    assert r["summary"] == ("Bought at 170, target 180 hit at 10:05, highest 225 (+55 points) at 10:40, "
                            "then hit SL 150 at 11:20")
    env.at("12:00", 400)
    assert env.row()["highest_premium"] == 225                       # nothing counts after the SL


def test_day_high_before_the_buy_is_not_counted(env):
    env.buy(170); env.at("10:10", 175)
    assert env.row()["highest_premium"] == 175                       # the day's high was 230


def test_spike_between_checks_is_caught(env):
    env.buy(170)
    env.fake.high = 241.5
    env.at("10:10", 200)
    assert env.row()["highest_premium"] == 241.5


def test_quick_dip_to_sl_between_checks_ends_tracking(env):
    env.fake.low = 160.0
    env.buy(170); env.at("10:10", 178)
    env.fake.low = 148.0
    env.at("10:15", 172)
    r = env.row()
    assert r["status"] == "SL_HIT" and r["highest_premium"] == 178


def test_sl_never_hit_ends_at_market_close(env):
    env.buy(170); env.at("14:00", 199); env.at("15:30", 185)
    r = env.row()
    assert r["status"] == "MARKET_CLOSE" and r["highest_premium"] == 199 and "SL not hit" in r["summary"]


def test_direct_sl(env):
    t = env.buy(170); env.at("10:10", 174); env.at("10:20", 149)
    env.sell(t, 147); env.at("10:21")
    r = env.row()
    assert r["status"] == "SL_HIT" and r["target_hit"] == "NO" and r["highest_points"] == 4
    assert r["exit_price"] == 147 and r["trade_points"] == -23       # filled in after tracking ended


def test_sl_update_from_channel_is_used(env):
    env.buy(170); env.at("10:05", 175, check=False)
    env.fake.modify_gtt = lambda **k: None
    run(env.mgr.handle_message(CALL.replace("150", "164"), 3))
    env.at("10:06"); env.at("10:10", 163)
    assert env.row()["stoploss"] == 164 and env.row()["status"] == "SL_HIT"


def test_restart_same_day_continues_and_next_day_is_marked_incomplete(env):
    env.buy(170); env.at("10:30", 190)
    env.fake.high = 236.0                                            # reached while the bot was down
    env.clock.now = env.clock.now.replace(hour=11)
    again = PremiumTracker(env.s, env.mgr.broker, env.mgr.resolver, env.mgr.store, env.repo)
    run(again.check())
    assert env.row()["highest_premium"] == 236
    env.clock.now += dt.timedelta(days=1)
    run(again.check())
    r = env.row()
    assert r["status"] == "INCOMPLETE" and "bot was off" in r["summary"]


def test_split_call_is_one_row(clock, env):
    env.s.lots_per_trade = 30
    env.s.overrides = {"NIFTY": {"max_lots_per_order": 27}}
    t = run(env.mgr.handle_message(CALL, 1))
    env.fake.move(170)
    for x, price in zip(env.mgr._group(t), (170, 171)):
        env.fake.fill(x.entry_order_id, x.quantity, price)
    run(env.mgr._check_entries()); run(env.tracker.check())
    rows = env.repo.for_day(TODAY.isoformat())
    assert len(rows) == 1 and rows[0]["quantity"] == 30 * LOT and rows[0]["start_price"] == 170.1


# ------------------------------------------------------------- calls the bot did NOT buy
def test_call_skipped_for_funds_is_followed(env):
    env.fake.candles = []
    env.fake.margins = lambda seg: {"net": 100.0}
    t = run(env.mgr.handle_message(CALL, 1)); env.at("10:01")
    assert t.status == Status.SKIPPED and env.row()["status"] == "WAITING"
    env.at("10:05", 171); env.at("10:30", 212); env.at("11:00", 149)
    r = env.row()
    assert r["bot_bought"] == "NO" and "not enough funds" in r["not_bought_reason"]
    assert r["start_price"] == 170 and r["highest_points"] == 42 and r["status"] == "SL_HIT"
    assert r["summary"] == ("Not bought, entry at 170, target 180 hit at 10:30, highest 212 (+42 points) at 10:30, "
                            "then hit SL 150 at 11:00")
    assert r["exit_price"] is None and not env.fake.placed


def test_price_too_high_call_starts_at_the_price_when_it_came(env):
    env.s.above_trigger_action = "market"
    env.fake.move(185)
    t = run(env.mgr.handle_message(CALL, 1)); env.at("10:01"); env.at("10:20", 205)
    assert t.status == Status.SKIPPED and env.row()["start_price"] == 185 and env.row()["highest_points"] == 20


def test_entry_never_reached(env):
    run(env.mgr.handle_message(CALL, 1)); env.at("10:01"); env.at("15:30", 160)
    assert env.row()["status"] == "ENTRY_NOT_REACHED" and "never reached" in env.row()["summary"]


def test_order_that_never_filled_is_followed(env):
    t = run(env.mgr.handle_message(CALL, 1)); env.at("10:01")
    env.fake.order_state[t.entry_order_id].update(status="REJECTED", status_message="RMS")
    run(env.mgr._check_entries()); env.at("10:10", 195)
    assert env.row()["bot_bought"] == "NO" and "RMS" in env.row()["not_bought_reason"]
    assert env.row()["highest_points"] == 25


def test_repost_is_one_row_with_the_new_sl_and_new_entry_is_a_new_row(env):
    env.fake.margins = lambda seg: {"net": 100.0}
    run(env.mgr.handle_message(CALL, 1)); env.at("10:01")
    run(env.mgr.handle_message(CALL.replace("150", "160"), 2)); env.at("10:02")
    assert env.row()["stoploss"] == 160 and env.row()["signal_ids"] == "1,2"
    run(env.mgr.handle_message(CALL.replace("170", "200"), 3)); env.at("10:03")
    assert len(env.repo.for_day(TODAY.isoformat())) == 2


def test_skipped_then_reposted_and_bought_is_the_same_row(env):
    env.fake.margins = lambda seg: {"net": 100.0}
    run(env.mgr.handle_message(CALL, 1)); env.at("10:01")
    env.fake.margins = lambda seg: {"net": 1e7}
    t = run(env.mgr.handle_message(CALL, 2)); env.at("10:03", 171, check=False)
    env.fake.fill(t.entry_order_id, LOT, 170.5); run(env.mgr._check_entries()); env.at("10:04", 188)
    r = env.row()
    assert r["bot_bought"] == "YES" and r["start_price"] == 170.5 and r["highest_points"] == 17.5


def test_high_before_a_late_fill_is_not_claimed(env):
    t = run(env.mgr.handle_message(CALL, 1)); env.at("10:01"); env.at("10:02", 200)
    env.at("10:09", 170.5, check=False)
    env.fake.fill(t.entry_order_id, LOT, 171); run(env.mgr._check_entries()); env.at("10:10")
    assert env.row()["start_price"] == 171 and env.row()["highest_premium"] == 171
    assert "already reached 200 (+30 points) at 10:02" in env.row()["summary"]


# ------------------------------------------------------------- never losing data
def test_long_gap_is_replayed_from_minute_candles_in_order(env):
    env.buy(170); env.at("10:05", 176)
    env.fake.candles = [("10:06", 176, 190, 175, 188), ("10:30", 188, 219, 186, 200), ("10:50", 200, 201, 148, 155),
                        ("11:10", 155, 260, 150, 250)]
    env.at("11:30", 245)
    r = env.row()
    assert r["status"] == "SL_HIT" and r["highest_premium"] == 219 and r["ended_at"] == "10:50:00"


def test_call_from_before_the_tracker_started_is_backfilled(env):
    env.fake.margins = lambda seg: {"net": 100.0}
    run(env.mgr.handle_message(CALL, 1))
    env.fake.candles = [("10:05", 165, 169, 164, 168), ("10:20", 168, 183, 167, 180), ("10:40", 180, 214, 178, 190)]
    env.at("11:00", 188)
    r = env.row()
    assert r["started_at"] == "10:20:00" and r["start_price"] == 170 and r["highest_premium"] == 214


def test_gap_without_candles_uses_day_high_and_says_so(env):
    env.buy(170); env.at("10:05", 176); env.fake.high = 233.0; env.at("11:00", 200)
    assert env.row()["highest_premium"] == 233 and "10:05-11:00" in env.row()["note"]


def test_yesterdays_price_is_ignored(env):
    env.fake.traded, env.fake.ltp_value = f"{TODAY - dt.timedelta(days=1)} 15:29:00", 160
    run(env.mgr.handle_message(CALL, 1))
    env.fake.ltp_value = 300; env.at("10:01")
    assert env.row()["status"] == "WAITING" and env.row()["last_premium"] is None


def test_one_bad_option_does_not_stop_the_others(env):
    env.fake.margins = lambda seg: {"net": 100.0}
    run(env.mgr.handle_message("Nifty 99999CE Good Above @ 100 Sl : 80", 1))
    run(env.mgr.handle_message(CALL, 2)); env.at("10:01"); env.at("10:02", 190)
    rows = {r["call"]: r for r in env.repo.for_day(TODAY.isoformat())}
    assert rows["NIFTY 25650 CE"]["highest_premium"] == 190 and rows["NIFTY 99999 CE"]["status"] == "WAITING"


def test_alert_when_prices_fail_for_minutes_and_when_back(env):
    sent = []

    async def notify(text): sent.append(text)
    env.tracker.notify = notify

    async def go():
        for minute in (0, 2, 4, 6):
            env.clock.now = env.clock.now.replace(minute=minute)
            await env.tracker._health(TimeoutError("x"))
        await env.tracker._health(None)
    run(go())
    assert len(sent) == 2 and "can't read prices" in sent[0] and "working again" in sent[1]


def test_what_if_targets_in_report(env):
    env.fake.margins = lambda seg: {"net": 100.0}
    run(env.mgr.handle_message(CALL, 1)); env.at("10:01"); env.at("10:05", 170); env.at("10:30", 195); env.at("11:00", 149)
    run(env.mgr.handle_message(CALL, 2)); env.at("11:01"); env.at("11:05", 170); env.at("11:30", 182); env.at("12:00", 149)
    text = Reports(env.mgr.store.db, "live").text(30)
    assert "target +10   hit   2 of 2   (100%)  total +20.0 points" in text
    assert "target +25   hit   1 of 2   ( 50%)  total +4.0 points" in text      # +25 and one SL at 149 = -21
    assert "target +30   hit   0 of 2   (  0%)  total -42.0 points" in text


def test_waits_while_an_exit_is_being_filled(env):
    t = env.buy(170); n = env.fake.ohlc_calls
    env.mgr.store.trades[t.id].status = Status.EXITING
    run(env.tracker.check())
    assert env.fake.ohlc_calls == n


def test_never_places_orders_and_errors_dont_escape(env):
    env.buy(170); placed = len(env.fake.placed)
    env.fake.quote = lambda keys: (_ for _ in ()).throw(TimeoutError())
    env.s.premium_track_seconds = 0.01

    async def go():
        env.tracker.start(); await asyncio.sleep(0.05)
        alive = not env.tracker._task.done()
        await env.tracker.stop()
        return alive
    assert run(go()) and len(env.fake.placed) == placed and not env.fake.modified and not env.fake.cancelled


def test_report_and_existing_database_upgrade(env):
    t = env.buy(170); env.at("10:05", 180); env.sell(t, 180); env.at("10:40", 225); env.at("11:20", 148)
    text = Reports(env.mgr.store.db, "live").text(30)
    assert "How far every call went before its SL" in text and "target +50   hit   1 of 1" in text and "highest 225 (+55 points)" in text
    env.mgr.store.db.conn.execute("DROP TABLE premium_tracking")     # a database from before this feature
    db = Database(env.s.db_file)
    assert PremiumRepository(db, "live").for_day(TODAY.isoformat()) == [] and db.query("SELECT COUNT(*) FROM trades")[0][0] == 1


def test_paper_mode_with_live_prices(env):
    env.s.trade_mode = "paper"
    market = KiteBroker.__new__(KiteBroker); market.kite = env.fake
    mgr = make(env.s, env.fake, broker=PaperBroker(market))
    repo = PremiumRepository(mgr.store.db, "paper")
    tr = PremiumTracker(env.s, mgr.broker, mgr.resolver, mgr.store, repo)
    run(mgr.handle_message(CALL, 9)); env.fake.move(170.5); run(mgr._check_entries()); run(tr.check())
    env.fake.move(210); run(tr.check())
    r = repo.for_day(TODAY.isoformat())[0]
    assert r["highest_premium"] == 210 and r["mode"] == "paper" and not env.fake.placed
