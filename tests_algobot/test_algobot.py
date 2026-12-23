"""Offline tests: a fake Kite client stands in for Zerodha. Run: python -m pytest tests_algobot -q"""

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from algobot import brokers, instruments, store as store_mod, trade_manager as tm_mod
from algobot.brokers import KiteBroker, PaperBroker
from algobot.config import IST, load_settings
from algobot.instruments import InstrumentResolver
from algobot.signal_parser import parse_signal
from algobot.db import Database, EventRepository, Reports, SignalRepository, TradeRepository
from algobot.store import Status, TradeStore
from algobot.trade_manager import TradeManager

TODAY = dt.date(2026, 12, 21)  # a Monday


# ----------------------------------------------------------------- parser
@pytest.mark.parametrize("text,expected", [
    ("Nifty 23500PE\nGood Above @ 180\nSl : 160", ("NIFTY", 23500, "PE", 180, 160)),
    ("Nifty 23250CE\n\nGood Above @ 165\n\nSl : 145", ("NIFTY", 23250, "CE", 165, 145)),
    ("NIFTY 23250 CE\ngood above@165\nSL:145", ("NIFTY", 23250, "CE", 165, 145)),
    ("Small Qty !!\n\nNifty 23000PE\n\nGood Above @ 175\n\nSl - 155", ("NIFTY", 23000, "PE", 175, 155)),
    ("nifty23500pe   buy above 180   sl 160", ("NIFTY", 23500, "PE", 180, 160)),
    ("Sensex 81000 PE\nAbove 210\nStop loss: 190", ("SENSEX", 81000, "PE", 210, 190)),
    ("Bank Nifty 51000CE Good Above @ 300 Sl : 270", ("BANKNIFTY", 51000, "CE", 300, 270)),
    ("Nifty 23500PE\nSl : 160\nGood Above @ 180", ("NIFTY", 23500, "PE", 180, 160)),
    ("NIFTY 25750 CE\nGood Above: 150 | SL: 130 | Target: 162", ("NIFTY", 25750, "CE", 150, 130)),
])
def test_parser_accepts(text, expected):
    s = parse_signal(text)
    assert s is not None
    assert (s.underlying, s.strike, s.option_type, s.entry_trigger, s.stoploss) == expected


def test_parser_target():
    assert parse_signal("NIFTY 25750 CE\nGood Above: 150 | SL: 130 | Target: 162").target == 162
    assert parse_signal("Nifty 25750CE Tgt 165 Good Above @ 150 Sl : 130").target == 165
    assert parse_signal("Nifty 25750CE Good Above @ 150 Sl : 130").target is None
    assert parse_signal("Nifty 25750CE Good Above @ 150 Sl : 130 Target 140").target is None  # below entry


@pytest.mark.parametrize("text", [
    "Good morning traders!", "Nifty 23500PE target hit 🎯", "Nifty 23500PE Good Above @ 180",
    "Nifty 23500PE Good Above @ 160 Sl : 180",  # SL above entry -> invalid
    "", None,
])
def test_parser_rejects(text):
    assert parse_signal(text) is None


# ----------------------------------------------------------------- fakes
def row(name, strike, typ, expiry, exch="NFO", lot=75, sym=None):
    return dict(name=name, strike=float(strike), instrument_type=typ, expiry=expiry, exchange=exch,
                lot_size=lot, tick_size=0.05, instrument_token=1,
                tradingsymbol=sym or f"{name}{expiry:%y%m%d}{strike}{typ}")


class FakeKite:
    VARIETY_REGULAR = "regular"; VALIDITY_DAY = "DAY"; ORDER_TYPE_LIMIT = "LIMIT"
    TRANSACTION_TYPE_BUY = "BUY"; TRANSACTION_TYPE_SELL = "SELL"; GTT_TYPE_OCO = "two-leg"

    def __init__(self):
        self.ltp_value = 170.0
        self.placed, self.gtts, self.cancelled = [], [], []
        self.order_state = {}
        self.net = {}            # tradingsymbol -> net qty
        self.sym_exchange = {}
        self.modified = []
        self.gtt_state = {"status": "active", "orders": []}
        self.instrument_rows = {
            "NFO": [row("NIFTY", 23500, "PE", TODAY + dt.timedelta(days=8)),
                    row("NIFTY", 23500, "PE", TODAY + dt.timedelta(days=1)),
                    row("NIFTY", 23500, "PE", TODAY - dt.timedelta(days=6))],
            "BFO": [row("SENSEX", 81000, "PE", TODAY + dt.timedelta(days=3), exch="BFO", lot=20)],
        }

    def profile(self): return {"user_id": "AB1234"}
    def instruments(self, exchange): return self.instrument_rows.get(exchange, [])
    def ltp(self, key): return {key: {"last_price": self.ltp_value}}

    def place_order(self, **kw):
        oid = str(len(self.placed) + 100)
        self.placed.append(kw)
        self.sym_exchange[kw["tradingsymbol"]] = kw["exchange"]
        self.order_state[oid] = dict(order_id=oid, status="TRIGGER PENDING", filled_quantity=0,
                                     average_price=0, tag=kw.get("tag"), status_message=None,
                                     tradingsymbol=kw["tradingsymbol"], transaction_type=kw["transaction_type"])
        return oid

    def orders(self): return list(self.order_state.values())

    def cancel_order(self, variety, order_id):
        self.cancelled.append(order_id)
        self.order_state[order_id]["status"] = "CANCELLED"

    def place_gtt(self, **kw):
        self.gtts.append(kw)
        return {"trigger_id": 555}

    def get_gtt(self, gid): return self.gtt_state

    def modify_order(self, variety, order_id, price, order_type):
        self.modified.append((order_id, price))
        self.order_state[order_id]["price"] = price

    def positions(self):
        return {"net": [dict(tradingsymbol=k, exchange=self.sym_exchange.get(k, "NFO"), product="NRML", quantity=v)
                        for k, v in self.net.items()]}

    # test helpers
    def fill(self, oid, qty, price, status="COMPLETE"):
        o = self.order_state[oid]
        sym = o["tradingsymbol"]
        sign = 1 if o["transaction_type"] == "BUY" else -1
        self.net[sym] = self.net.get(sym, 0) + sign * (qty - o["filled_quantity"])
        o.update(status=status, filled_quantity=qty, average_price=price)

    def add_order(self, oid, status, qty=0, price=0, side="SELL", sym=None):
        self.order_state[oid] = dict(order_id=oid, status=status, filled_quantity=0, average_price=0, tag=None,
                                     status_message="price band", transaction_type=side,
                                     tradingsymbol=sym or self.instrument_rows["NFO"][1]["tradingsymbol"])
        if qty:
            self.fill(oid, qty, price, status)


@pytest.fixture
def clock(monkeypatch):
    holder = SimpleNamespace(now=dt.datetime.combine(TODAY, dt.time(10, 0), tzinfo=IST))
    for mod in (tm_mod, store_mod, instruments, brokers):
        monkeypatch.setattr(mod, "now_ist", lambda: holder.now)
    return holder


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for k, v in dict(TRADE_MODE="live", TELEGRAM_CHANNEL_ID="@x", TELEGRAM_API_ID="1", TELEGRAM_API_HASH="h",
                     KITE_API_KEY="k", KITE_ACCESS_TOKEN="t", LOTS_PER_TRADE="2", ORDER_PRODUCT="NRML",
                     ENTRY_TRIGGER_OFFSET="0", ENTRY_LIMIT_BUFFER="2", TARGET_POINTS="10", SL_LIMIT_BUFFER="2", ENTRY_CANCEL_TIME="15:15",
                     STATE_FILE=str(tmp_path / "t.json"), LOG_FILE=str(tmp_path / "l.log"),
                     DB_FILE=str(tmp_path / "bot.db"),
                     PARTIAL_FILL_WAIT_SECONDS="60", ABOVE_TRIGGER_ACTION="skip").items():
        monkeypatch.setenv(k, v)
    s = load_settings(tmp_path / "missing.env")
    assert s.validate() == []
    return s


def repos(settings):
    """Every test runs on a real SQLite database file."""
    db = Database(settings.db_file)
    return dict(store=TradeRepository(db), signals=SignalRepository(db, settings.trade_mode),
                events=EventRepository(db, settings.trade_mode))


def make(settings, fake, broker=None):
    if broker is None:
        broker = KiteBroker.__new__(KiteBroker)
        broker.kite = fake
    if isinstance(broker, PaperBroker):
        resolver = InstrumentResolver(broker.market.instruments) if broker.market else None
    else:
        resolver = InstrumentResolver(broker.instruments)
    return TradeManager(settings, broker, resolver, **repos(settings))


def run(coro):
    return asyncio.run(coro)


# ----------------------------------------------------------------- instruments
def test_resolver_nearest_expiry_and_bfo(clock):
    fake = FakeKite()
    r = InstrumentResolver(fake.instruments)
    inst = r.resolve("NIFTY", 23500, "PE")
    assert inst.expiry == TODAY + dt.timedelta(days=1) and inst.exchange == "NFO"
    sx = r.resolve("SENSEX", 81000, "PE")
    assert sx.exchange == "BFO" and sx.lot_size == 20


# ----------------------------------------------------------------- live flow
def test_full_flow_entry_then_oco(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE\nGood Above @ 180\nSl : 160", 1))
    assert trade.status == Status.ENTRY_PENDING
    entry = fake.placed[0]
    assert entry["order_type"] == "SL" and entry["trigger_price"] == 180 and entry["price"] == 182
    assert entry["quantity"] == 150 and entry["exchange"] == "NFO" and entry["product"] == "NRML"

    fake.fill(trade.entry_order_id, 150, 181.3)
    fake.ltp_value = 182
    run(mgr._check_entries())
    gtt = fake.gtts[0]
    assert gtt["trigger_type"] == "two-leg"
    assert gtt["trigger_values"] == [159, 191.3]        # message SL 160 -> trigger 159
    assert [o["price"] for o in gtt["orders"]] == [157, 191.3]   # sell limit 159 - 2
    assert all(o["transaction_type"] == "SELL" and o["quantity"] == 150 for o in gtt["orders"])
    assert mgr.store.trades[trade.id].status == Status.PROTECTED


def test_price_already_above_trigger_skips(clock, settings):
    fake = FakeKite(); fake.ltp_value = 185
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    assert trade.status == Status.SKIPPED and not fake.placed


def test_price_above_entry_buys_at_market_user_example(clock, settings):
    """Entry 165, SL 145, LTP 170 -> buy now; fill 171 -> SL unchanged, target 181."""
    settings.above_trigger_action = "market"
    fake = FakeKite(); fake.ltp_value = 170
    fake.instrument_rows["NFO"].append(row("NIFTY", 23250, "CE", TODAY + dt.timedelta(days=1)))
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23250CE\n\nGood Above @ 165\n\nSl : 145"))
    assert trade.status == Status.ENTRY_PENDING and trade.market_entry
    entry = fake.placed[0]
    assert entry["order_type"] == "LIMIT" and entry["price"] == 172 and "trigger_price" not in entry
    fake.fill(trade.entry_order_id, 150, 171)
    fake.ltp_value = 171.5
    run(mgr._check_entries())
    gtt = fake.gtts[0]
    assert gtt["trigger_values"] == [144, 181]                    # SL rule unchanged, target = 171 + 10
    assert [o["price"] for o in gtt["orders"]] == [142, 181]


def test_market_entry_ignores_message_target(clock, settings):
    settings.above_trigger_action = "market"
    fake = FakeKite(); fake.ltp_value = 185
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 | SL 160 | Target 190"))
    fake.fill(trade.entry_order_id, 150, 186)
    fake.ltp_value = 186
    run(mgr._check_entries())
    assert fake.gtts[0]["trigger_values"][1] == 196


def test_market_entry_not_filled_is_cancelled(clock, settings):
    settings.above_trigger_action = "market"
    fake = FakeKite(); fake.ltp_value = 185
    mgr = make(settings, fake)
    trade = run(mgr.handle_message(SIG.format(180)))
    fake.order_state[trade.entry_order_id]["status"] = "OPEN"
    clock.now += dt.timedelta(seconds=21)
    run(mgr._check_entries())
    assert fake.cancelled == [trade.entry_order_id]
    run(mgr._check_entries())
    assert mgr.store.trades[trade.id].status == Status.NO_FILL


def test_market_entry_respects_max_points(clock, settings):
    settings.above_trigger_action = "market"
    settings.max_chase_points = 5
    fake = FakeKite(); fake.ltp_value = 190
    mgr = make(settings, fake)
    trade = run(mgr.handle_message(SIG.format(180)))
    assert trade.status == Status.SKIPPED and not fake.placed


def test_default_above_trigger_is_market(monkeypatch, tmp_path):
    monkeypatch.delenv("ABOVE_TRIGGER_ACTION", raising=False)
    monkeypatch.delenv("MAX_CHASE_POINTS", raising=False)
    s = load_settings(tmp_path / "none.env")
    assert s.above_trigger_action == "market" and s.max_chase_points == 10


@pytest.mark.parametrize("ltp,taken", [(177, False), (175.05, False), (175, True), (170, True)])
def test_ignore_if_more_than_10_points_above_entry(clock, settings, ltp, taken):
    """Entry 165: LTP 177 -> ignored, LTP 175 -> bought at market."""
    settings.above_trigger_action = "market"
    settings.max_chase_points = 10
    fake = FakeKite(); fake.ltp_value = ltp
    fake.instrument_rows["NFO"].append(row("NIFTY", 23250, "CE", TODAY + dt.timedelta(days=1)))
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23250CE\n\nGood Above @ 165\n\nSl : 145"))
    if taken:
        assert trade.status == Status.ENTRY_PENDING and fake.placed
    else:
        assert trade.status == Status.SKIPPED and "more than MAX_CHASE_POINTS 10" in trade.note and not fake.placed


def test_duplicate_signal_ignored(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", 1))
    assert run(mgr.handle_message("Nifty 23500PE\nGood Above @ 180\nSL: 160", 2)) is None
    assert len(fake.placed) == 1


def test_rejected_entry_no_gtt(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    fake.order_state[trade.entry_order_id].update(status="REJECTED", status_message="Insufficient funds")
    run(mgr._check_entries())
    assert mgr.store.trades[trade.id].status == Status.NO_FILL and not fake.gtts


def test_partial_fill_cancel_then_gtt_for_filled_qty(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    oid = trade.entry_order_id
    fake.fill(oid, 75, 181, status="OPEN")
    run(mgr._check_entries())                     # partial noted
    clock.now += dt.timedelta(seconds=61)
    run(mgr._check_entries())                     # waited too long -> cancel remainder
    assert fake.cancelled == [oid]
    fake.ltp_value = 183
    run(mgr._check_entries())                     # now CANCELLED with 75 filled -> protect 75
    assert fake.gtts[0]["orders"][0]["quantity"] == 75


def test_cutoff_cancels_untriggered_entry(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    clock.now = clock.now.replace(hour=15, minute=15)
    run(mgr._check_entries())
    run(mgr._check_entries())
    assert fake.cancelled == [trade.entry_order_id]
    assert mgr.store.trades[trade.id].status == Status.NO_FILL and not fake.gtts


def test_signal_after_cutoff_and_weekend_skipped(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    clock.now = clock.now.replace(hour=15, minute=20)
    assert run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", 1)).status == Status.SKIPPED
    clock.now = dt.datetime.combine(TODAY - dt.timedelta(days=1), dt.time(11), tzinfo=IST)
    assert run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", 2)).status == Status.SKIPPED
    assert not fake.placed


def test_fill_below_sl_exits_immediately(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    fake.fill(trade.entry_order_id, 150, 181)
    fake.ltp_value = 158
    run(mgr._check_entries())
    assert not fake.gtts
    exit_order = fake.placed[-1]
    assert exit_order["transaction_type"] == "SELL" and exit_order["price"] == 156
    assert mgr.store.trades[trade.id].status == Status.EXITING
    fake.fill(mgr.store.trades[trade.id].exit_order_id, 150, 157)
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.CLOSED and t.pnl == (157 - 181) * 150


def test_place_order_timeout_recovered_by_tag(clock, settings):
    fake = FakeKite()
    real_place = fake.place_order

    def flaky(**kw):
        real_place(**kw)
        raise TimeoutError("read timed out")
    fake.place_order = flaky
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    assert trade.status == Status.ENTRY_PENDING and trade.entry_order_id == "100"


# ----------------------------------------------------------------- paper
def test_paper_with_live_prices(clock, settings):
    settings.trade_mode = "paper"
    fake = FakeKite(); fake.ltp_value = 175
    market = KiteBroker.__new__(KiteBroker); market.kite = fake
    paper = PaperBroker(market)
    mgr = make(settings, fake, broker=paper)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    run(mgr._check_entries())
    assert mgr.store.trades[trade.id].status == Status.ENTRY_PENDING   # not triggered yet
    fake.ltp_value = 180.5
    run(mgr._check_entries())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.PROTECTED and t.avg_fill_price == 180.5 and t.target_price == 190.5
    fake.ltp_value = 191
    run(mgr._check_gtts())
    assert mgr.store.trades[trade.id].status == Status.EXITING
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.CLOSED and t.pnl == round((190.5 - 180.5) * 150, 2)
    assert not fake.placed and not fake.gtts   # nothing went to the real broker


def test_offline_paper(clock, settings):
    settings.trade_mode = "paper"
    mgr = make(settings, None, broker=PaperBroker(None))
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    run(mgr._check_entries())
    assert mgr.store.trades[trade.id].status == Status.PROTECTED


def test_state_survives_restart(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160"))
    reloaded = TradeRepository(Database(settings.db_file))
    assert reloaded.trades[trade.id].entry_order_id == trade.entry_order_id


def test_live_rejects_mis(settings):
    settings.order_product = "MIS"
    assert any("NRML" in p for p in settings.validate())


# ----------------------------------------------------------------- new behaviour
SIG = "Nifty 23500PE Good Above @ {} Sl : 160"


def test_target_from_message_used_for_gtt(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 | SL: 160 | Target: 192"))
    fake.fill(trade.entry_order_id, 150, 181)
    fake.ltp_value = 182
    run(mgr._check_entries())
    assert fake.gtts[0]["trigger_values"] == [159, 192]


def test_repeat_same_price_ignored(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    run(mgr.handle_message(SIG.format(180), 1))
    assert run(mgr.handle_message(SIG.format(180), 2)) is None
    assert len(fake.placed) == 1


def test_new_price_replaces_pending_entry(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    first = run(mgr.handle_message(SIG.format(180), 1))
    second = run(mgr.handle_message(SIG.format(185), 2))
    assert fake.cancelled == [first.entry_order_id]
    assert mgr.store.trades[first.id].status == Status.REPLACED
    assert second.status == Status.ENTRY_PENDING and fake.placed[-1]["trigger_price"] == 185
    assert len(fake.placed) == 2


def test_new_price_after_fill_is_second_trade(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    first = run(mgr.handle_message(SIG.format(180), 1))
    fake.fill(first.entry_order_id, 150, 181)
    fake.ltp_value = 182
    run(mgr._check_entries())
    assert mgr.store.trades[first.id].status == Status.PROTECTED
    second = run(mgr.handle_message(SIG.format(190), 2))
    assert second.status == Status.ENTRY_PENDING and not fake.cancelled
    assert mgr.store.trades[first.id].status == Status.PROTECTED


def test_replace_when_old_filled_during_cancel(clock, settings, monkeypatch):
    fake = FakeKite()
    mgr = make(settings, fake)
    first = run(mgr.handle_message(SIG.format(180), 1))

    def cancel_but_already_filled(variety, order_id):
        fake.cancelled.append(order_id)
        fake.fill(order_id, 150, 181)
    fake.cancel_order = cancel_but_already_filled
    second = run(mgr.handle_message(SIG.format(185), 2))
    assert mgr.store.trades[first.id].status == Status.PROTECTED   # filled one still gets its GTT
    assert second.status == Status.ENTRY_PENDING


def test_skip_when_kite_has_untracked_order(clock, settings):
    fake = FakeKite()
    fake.add_order("999", "TRIGGER PENDING", side="BUY")
    mgr = make(settings, fake)
    trade = run(mgr.handle_message(SIG.format(180)))
    assert trade.status == Status.SKIPPED and "not placed by this bot" in trade.note and not fake.placed


def test_skip_when_kite_has_untracked_position(clock, settings):
    fake = FakeKite()
    fake.net[fake.instrument_rows["NFO"][1]["tradingsymbol"]] = 75
    mgr = make(settings, fake)
    trade = run(mgr.handle_message(SIG.format(180)))
    assert trade.status == Status.SKIPPED and not fake.placed


def _protected(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message(SIG.format(180)))
    fake.fill(trade.entry_order_id, 150, 181)
    fake.ltp_value = 183
    run(mgr._check_entries())
    return fake, mgr, trade


def test_gtt_trigger_closes_only_after_exit_fills_and_flat(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("777", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": None},
                                                         {"result": {"order_result": {"order_id": "777"}}}]}
    run(mgr._check_gtts())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.EXITING and t.exit_order_id == "777"
    run(mgr._check_exits())
    assert mgr.store.trades[trade.id].status == Status.EXITING       # not filled yet
    fake.fill("777", 150, 191)
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.CLOSED and t.exit_price == 191 and t.pnl == (191 - 181) * 150


def test_exit_rejected_needs_review(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("778", "REJECTED")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "778"}}}]}
    run(mgr._check_gtts())
    run(mgr._check_exits())
    assert mgr.store.trades[trade.id].status == Status.NEEDS_REVIEW


def test_exit_not_filled_in_time_needs_review(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("779", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "779"}}}]}
    run(mgr._check_gtts())
    clock.now += dt.timedelta(seconds=61)
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.NEEDS_REVIEW and "EXIT MANUALLY" in t.note


def test_sl_example_180(clock, settings):
    fake = FakeKite(); fake.ltp_value = 190
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Nifty 23500PE Good Above @ 200 Sl : 180"))
    fake.fill(trade.entry_order_id, 150, 200)
    fake.ltp_value = 201
    run(mgr._check_entries())
    gtt = fake.gtts[0]
    assert gtt["trigger_values"][0] == 179 and gtt["orders"][0]["price"] == 177


def test_exit_chase_moves_limit_then_closes(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("780", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "780"}}}]}
    run(mgr._check_gtts())
    run(mgr._check_exits())
    assert fake.modified == []                         # waits EXIT_CHASE_AFTER_SECONDS first
    fake.ltp_value = 150.3
    clock.now += dt.timedelta(seconds=5)
    run(mgr._check_exits())
    assert fake.modified == [("780", 149.3)]           # LTP - 1
    clock.now += dt.timedelta(seconds=1)
    run(mgr._check_exits())
    assert len(fake.modified) == 1                     # waits EXIT_CHASE_INTERVAL_SECONDS
    fake.ltp_value = 147
    clock.now += dt.timedelta(seconds=3)
    run(mgr._check_exits())
    assert fake.modified[-1] == ("780", 146)
    fake.fill("780", 150, 146.2)
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.CLOSED and t.exit_price == 146.2


def test_exit_chase_gives_up_after_max_tries(clock, settings):
    settings.exit_chase_max_tries = 2
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("781", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "781"}}}]}
    run(mgr._check_gtts())
    for _ in range(4):
        clock.now += dt.timedelta(seconds=5)
        run(mgr._check_exits())
    assert len(fake.modified) == 2
    assert mgr.store.trades[trade.id].status == Status.NEEDS_REVIEW


def test_alerts_sent(clock, settings):
    sent = []

    async def notifier(text):
        sent.append(text)
    fake = FakeKite()
    mgr = make(settings, fake)
    mgr.notifier = notifier

    async def scenario():
        trade = await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160")
        fake.fill(trade.entry_order_id, 150, 181)
        fake.ltp_value = 183
        await mgr._check_entries()
        await asyncio.sleep(0)
    run(scenario())
    assert any("ENTRY_PENDING" in m for m in sent)
    assert any("PROTECTED" in m and "SL 159" in m and "target 191" in m for m in sent)


def test_default_entry_buffer_is_one(monkeypatch, tmp_path):
    monkeypatch.delenv("ENTRY_LIMIT_BUFFER", raising=False)
    assert load_settings(tmp_path / "none.env").entry_limit_buffer == 1.0


# ----------------------------------------------------------------- database
def test_same_telegram_message_never_traded_twice_even_after_restart(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    run(mgr.handle_message(SIG.format(180), "-100123:55"))
    mgr2 = make(settings, fake)                      # "restart": new manager, same database file
    assert run(mgr2.handle_message(SIG.format(180), "-100123:55")) is None
    assert len(fake.placed) == 1


def test_signal_decisions_recorded(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    run(mgr.handle_message("Good morning everyone", "c:1"))
    t1 = run(mgr.handle_message(SIG.format(180), "c:2"))
    run(mgr.handle_message(SIG.format(180), "c:3"))          # repeat
    run(mgr.handle_message(SIG.format(185), "c:4"))          # replaces pending 180
    fake.ltp_value = 200
    run(mgr.handle_message("Nifty 23500PE Good Above @ 186 Sl : 166", "c:5"))   # 14 pts above -> skipped
    rows = {r["message_ref"]: r for r in mgr.signals.db.query("SELECT * FROM signals")}
    assert rows["c:1"]["decision"] == "NOT_A_SIGNAL" and rows["c:1"]["parsed_ok"] == 0
    assert rows["c:2"]["decision"] == "TRADED" and rows["c:2"]["trade_id"] == t1.id
    assert rows["c:2"]["entry"] == 180 and rows["c:2"]["stoploss"] == 160
    assert rows["c:3"]["decision"] == "DUPLICATE_IGNORED"
    assert rows["c:4"]["decision"] == "TRADED" and "replaced pending entry 180" in rows["c:4"]["decision_reason"]
    assert rows["c:5"]["decision"] == "SKIPPED" and "MAX_CHASE_POINTS" in rows["c:5"]["decision_reason"]


def test_trade_timeline_and_report(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.add_order("790", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "790"}}}]}
    run(mgr._check_gtts())
    fake.fill("790", 150, 191)
    run(mgr._check_exits())
    events = [e["event"] for e in mgr.events.for_trade(trade.id)]
    for expected in ("TRADE_CREATED", "ORDER_PLACED", "STATUS_ENTRY_PENDING", "ENTRY_FILLED", "GTT_PLACED",
                     "STATUS_PROTECTED", "EXIT_STARTED", "EXIT_FILLED", "STATUS_CLOSED"):
        assert expected in events, expected
    t = TradeRepository(Database(settings.db_file)).get(trade.id)
    assert t.status == Status.CLOSED and t.exit_reason == "TARGET" and t.pnl == 1500 and t.pnl_points == 10
    assert t.ltp_at_signal == 170 and t.target_source == "fill+10" and t.filled_at and t.exited_at
    report = Reports(mgr.store.db, "live").text(30)
    assert "TOTAL" in report and "1500" in report and "TARGET" in report


def test_import_old_json(clock, settings):
    old = TradeStore(settings.state_file)
    mgr = TradeManager(settings, PaperBroker(None), None, old)
    run(mgr.handle_message(SIG.format(180), 9))
    assert settings.state_file.exists()
    repo = TradeRepository(Database(settings.db_file))
    assert repo.import_json(settings.state_file) == 1
    repo2 = TradeRepository(Database(settings.db_file))
    assert len(repo2.trades) == 1 and not settings.state_file.exists()


def test_new_trade_fields_become_columns(tmp_path):
    db = Database(tmp_path / "x.db")
    cols = {r["name"] for r in db.query("PRAGMA table_info(trades)")}
    assert {"id", "status", "pnl", "exit_chase_count", "market_entry", "ltp_at_signal"} <= cols


# ----------------------------------------------------------------- indicative alerts / updates
def _alerts(mgr):
    sent = []

    async def notifier(text):
        sent.append(text)
    mgr.notifier = notifier
    return sent


def _drain():
    async def nop():
        await asyncio.sleep(0)
    return nop()


def test_sl_hit_alert_is_red_with_day_pnl(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    sent = _alerts(mgr)
    fake.add_order("801", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "801"}}}]}

    async def go():
        await mgr._check_gtts()
        fake.fill("801", 150, 157)
        await mgr._check_exits()
        await asyncio.sleep(0)
    run(go())
    closed = [m for m in sent if "STOPLOSS HIT" in m]
    assert closed and closed[0].startswith("\U0001f537 NIFTY\n\U0001f534\U0001f534\U0001f534")
    assert "-\u20b93,600.00" in closed[0] and "Today's P&L" in closed[0] and "0W / 1L" in closed[0]


def test_target_hit_alert_is_green(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    sent = _alerts(mgr)
    fake.add_order("802", "OPEN")
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "802"}}}]}

    async def go():
        await mgr._check_gtts()
        fake.fill("802", 150, 191)
        await mgr._check_exits()
        await asyncio.sleep(0)
    run(go())
    closed = [m for m in sent if "TARGET HIT" in m][0]
    assert closed.startswith("\U0001f537 NIFTY\n\U0001f7e2\U0001f7e2\U0001f7e2") and "+\u20b91,500.00" in closed and "1W / 0L" in closed
    assert "\U0001f7e2" in mgr.summary() and "+\u20b91,500.00" in mgr.summary()


def test_duplicate_call_alert_has_details(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    sent = _alerts(mgr)

    async def go():
        await mgr.handle_message(SIG.format(180), 1)
        await mgr.handle_message(SIG.format(180), 2)
        await asyncio.sleep(0)
    run(go())
    dup = [m for m in sent if "DUPLICATE CALL IGNORED" in m][0]
    assert "entry 180 | SL 160" in dup and "Already running" in dup and len(fake.placed) == 1


def test_same_entry_new_sl_updates_pending_trade(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    sent = _alerts(mgr)

    async def go():
        t = await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", 1)
        await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 165 Target 200", 2)
        await asyncio.sleep(0)
        return t
    t = run(go())
    assert len(fake.placed) == 1 and mgr.store.trades[t.id].stoploss == 165 and mgr.store.trades[t.id].signal_target == 200
    upd = [m for m in sent if "ORDER UPDATED" in m][0]
    assert "SL 160 \u2192 165" in upd and "target fill+N \u2192 200" in upd
    fake.fill(t.entry_order_id, 150, 181)
    fake.ltp_value = 182
    run(mgr._check_entries())
    assert fake.gtts[0]["trigger_values"] == [164, 200]


def test_same_entry_new_sl_modifies_live_gtt(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.modified_gtts = []
    fake.modify_gtt = lambda **kw: fake.modified_gtts.append(kw)
    sent = _alerts(mgr)

    async def go():
        await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 170", 5)
        await asyncio.sleep(0)
    run(go())
    assert fake.modified_gtts[0]["trigger_values"] == [169, 191]
    assert [o["price"] for o in fake.modified_gtts[0]["orders"]] == [167, 191]
    assert mgr.store.trades[trade.id].sl_trigger == 169
    assert any("ORDER UPDATED" in m and "SL 160 \u2192 170" in m for m in sent)


def test_update_not_applied_when_price_beyond_new_sl(clock, settings):
    fake, mgr, trade = _protected(clock, settings)
    fake.modify_gtt = lambda **kw: (_ for _ in ()).throw(AssertionError("must not modify"))
    sent = _alerts(mgr)
    fake.ltp_value = 172

    async def go():
        await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 175", 6)
        await asyncio.sleep(0)
    run(go())
    assert any("UPDATE NOT APPLIED" in m for m in sent) and mgr.store.trades[trade.id].stoploss == 160


def test_entry_change_alert_shows_old_and_new(clock, settings):
    fake = FakeKite()
    mgr = make(settings, fake)
    sent = _alerts(mgr)

    async def go():
        await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", 1)
        await mgr.handle_message("Nifty 23500PE Good Above @ 185 Sl : 170", 2)
        await asyncio.sleep(0)
    run(go())
    upd = [m for m in sent if "ORDER UPDATED" in m][0]
    assert "entry 180 \u2192 185" in upd and "SL 160 \u2192 170" in upd



# ----------------------------------------------------------------- SENSEX (BSE, BFO segment)
@pytest.mark.parametrize("text,expected", [
    ("Sensex 85000CE\n\nGood Above @ 250\n\nSl : 230", (85000, "CE", 250, 230)),
    ("SENSEX 85000 PE\nGood Above@310\nSL:290", (85000, "PE", 310, 290)),
    ("Small Qty ! Risky\n\nSensex 84900pe\n\nGood Above @ 199\nSl - 185", (84900, "PE", 199, 185)),
    ("sensex 85100 ce buy above 222 sl 205 target 260", (85100, "CE", 222, 205)),
])
def test_parser_sensex(text, expected):
    s = parse_signal(text)
    assert s and s.underlying == "SENSEX" and (s.strike, s.option_type, s.entry_trigger, s.stoploss) == expected


def _sensex_fake():
    fake = FakeKite()
    fake.instrument_rows["BFO"] = [
        row("SENSEX", 85000, "CE", TODAY + dt.timedelta(days=3), exch="BFO", lot=20, sym="SENSEX26D2485000CE"),
        row("SENSEX", 85000, "CE", TODAY + dt.timedelta(days=10), exch="BFO", lot=20, sym="SENSEX26D3185000CE"),
    ]
    fake.ltp_value = 240
    return fake


def test_sensex_full_live_flow_uses_bfo(clock, settings):
    fake = _sensex_fake()
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Sensex 85000CE\nGood Above @ 250\nSl : 230", "s:1"))
    assert trade.status == Status.ENTRY_PENDING
    entry = fake.placed[0]
    assert entry["exchange"] == "BFO" and entry["tradingsymbol"] == "SENSEX26D2485000CE"   # nearest expiry
    assert entry["quantity"] == 40 and entry["trigger_price"] == 250                        # 2 lots x 20
    fake.fill(trade.entry_order_id, 40, 251)
    fake.ltp_value = 252
    run(mgr._check_entries())
    gtt = fake.gtts[0]
    assert gtt["exchange"] == "BFO" and gtt["trigger_values"] == [229, 261]
    assert all(o["exchange"] == "BFO" and o["quantity"] == 40 for o in gtt["orders"])
    fake.add_order("900", "OPEN", sym="SENSEX26D2485000CE")
    fake.sym_exchange["SENSEX26D2485000CE"] = "BFO"
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": "900"}}}]}
    run(mgr._check_gtts())
    fake.fill("900", 40, 261)
    run(mgr._check_exits())
    t = mgr.store.trades[trade.id]
    assert t.status == Status.CLOSED and t.exit_reason == "TARGET" and t.pnl == 400


def test_sensex_and_nifty_calls_run_side_by_side(clock, settings):
    fake = _sensex_fake()
    mgr = make(settings, fake)
    fake.ltp_value = 170
    n = run(mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", "n:1"))
    fake.ltp_value = 240
    s = run(mgr.handle_message("Sensex 85000CE Good Above @ 250 Sl : 230", "s:1"))
    assert n.status == s.status == Status.ENTRY_PENDING
    assert [p["exchange"] for p in fake.placed] == ["NFO", "BFO"]


def test_sensex_untracked_position_check_uses_bfo(clock, settings):
    fake = _sensex_fake()
    fake.net["SENSEX26D2485000CE"] = 20
    fake.sym_exchange["SENSEX26D2485000CE"] = "BFO"
    mgr = make(settings, fake)
    trade = run(mgr.handle_message("Sensex 85000CE Good Above @ 250 Sl : 230"))
    assert trade.status == Status.SKIPPED and not fake.placed


def test_per_underlying_overrides(clock, tmp_path, monkeypatch, settings):
    monkeypatch.setenv("SENSEX_TARGET_POINTS", "25")
    monkeypatch.setenv("SENSEX_MAX_CHASE_POINTS", "30")
    monkeypatch.setenv("SENSEX_LOTS_PER_TRADE", "1")
    monkeypatch.setenv("ABOVE_TRIGGER_ACTION", "market")
    s2 = load_settings(tmp_path / "none.env")
    assert s2.validate() == []
    assert s2.for_underlying("SENSEX").target_points == 25 and s2.for_underlying("NIFTY").target_points == 10
    fake = _sensex_fake()
    fake.ltp_value = 270                      # 20 above entry: allowed for SENSEX (30), not for NIFTY (10)
    mgr = make(s2, fake)
    trade = run(mgr.handle_message("Sensex 85000CE Good Above @ 250 Sl : 230"))
    assert trade.status == Status.ENTRY_PENDING and fake.placed[0]["quantity"] == 20
    fake.fill(trade.entry_order_id, 20, 271)
    fake.ltp_value = 272
    run(mgr._check_entries())
    assert fake.gtts[0]["trigger_values"][1] == 296                                     # 271 + 25


def test_bad_override_is_reported(tmp_path, monkeypatch, settings):
    monkeypatch.setenv("SENSEX_TARGET_POINTS", "0")
    assert any("SENSEX" in p and "TARGET_POINTS" in p for p in load_settings(tmp_path / "x.env").validate())


def test_preload_failure_is_not_fatal(clock):
    calls = []

    def fetch(exchange):
        calls.append(exchange)
        if exchange == "BFO":
            raise RuntimeError("BFO down")
        return [row("NIFTY", 23500, "PE", TODAY)]
    r = InstrumentResolver(fetch)
    r.preload(("NIFTY", "SENSEX"))
    assert sorted(calls) == ["BFO", "NFO"]


def test_sensex_user_example_market_entry_target_30(clock, tmp_path, monkeypatch, settings):
    """Sensex 74400CE / Good Above @ 250 / Sl : 210 with LTP 255 -> buy at CMP; target = fill + 30."""
    monkeypatch.setenv("SENSEX_TARGET_POINTS", "30")
    monkeypatch.setenv("ABOVE_TRIGGER_ACTION", "market")
    s2 = load_settings(tmp_path / "none.env")
    fake = FakeKite()
    fake.instrument_rows["BFO"] = [row("SENSEX", 74400, "CE", TODAY + dt.timedelta(days=2), exch="BFO", lot=20,
                                       sym="SENSEX26D2374400CE")]
    fake.ltp_value = 255
    mgr = make(s2, fake)
    trade = run(mgr.handle_message("Sensex 74400CE\n\nGood Above @ 250\n\nSl : 210"))
    entry = fake.placed[0]
    assert trade.market_entry and entry["order_type"] == "LIMIT" and entry["price"] == 257 and entry["exchange"] == "BFO"
    fake.fill(trade.entry_order_id, entry["quantity"], 256)
    fake.ltp_value = 257
    run(mgr._check_entries())
    gtt = fake.gtts[0]
    assert gtt["trigger_values"] == [209, 286] and [o["price"] for o in gtt["orders"]] == [207, 286]


def test_index_tags_on_alerts_summary_and_report(clock, tmp_path, monkeypatch, settings):
    monkeypatch.setenv("ABOVE_TRIGGER_ACTION", "skip")
    fake = FakeKite()
    fake.instrument_rows["BFO"] = [row("SENSEX", 74400, "CE", TODAY + dt.timedelta(days=2), exch="BFO", lot=20,
                                       sym="SENSEX26D2374400CE")]
    mgr = make(settings, fake)
    sent = _alerts(mgr)

    async def go():
        fake.ltp_value = 170
        n = await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 160", "n:1")
        fake.ltp_value = 240
        s = await mgr.handle_message("Sensex 74400CE Good Above @ 250 Sl : 210", "s:1")
        for t, fill, ex_id, exit_px, sym in ((n, 181, "n1", 191, None), (s, 251, "s1", 208, "SENSEX26D2374400CE")):
            fake.fill(t.entry_order_id, t.quantity, fill)
            fake.ltp_value = fill + 1
            await mgr._check_entries()
            fake.add_order(ex_id, "OPEN", sym=sym)
            if sym:
                fake.sym_exchange[sym] = "BFO"
            fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": ex_id}}}]}
            await mgr._check_gtts()
            fake.fill(ex_id, t.quantity, exit_px)
            await mgr._check_exits()
        await asyncio.sleep(0)
    run(go())
    nifty_tp = [m for m in sent if "TARGET HIT" in m][0]
    sensex_sl = [m for m in sent if "STOPLOSS HIT" in m][0]
    assert nifty_tp.startswith("\U0001f537 NIFTY\n") and sensex_sl.startswith("\U0001f536 SENSEX\n")
    assert all(m.startswith(("\U0001f537 NIFTY", "\U0001f536 SENSEX")) for m in sent)
    assert "\U0001f537 NIFTY +\u20b91,500.00 | \U0001f536 SENSEX -\u20b91,720.00" in sensex_sl
    summary = mgr.summary()
    assert "\U0001f537 NIFTY \U0001f7e2" in summary and "\U0001f536 SENSEX \U0001f534" in summary
    rep = Reports(mgr.store.db, "live").text(30)
    assert "By index" in rep and "\U0001f536 SENSEX" in rep


# ----------------------------------------------------------------- freeze-limit slicing
def _big(settings, monkeypatch, tmp_path, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    return load_settings(tmp_path / "none.env")


def _exit_slice(fake, mgr, t, oid, price):
    fake.add_order(oid, "OPEN", sym=t.tradingsymbol)
    fake.sym_exchange[t.tradingsymbol] = t.exchange
    fake.gtt_state = {"status": "triggered", "orders": [{"result": {"order_result": {"order_id": oid}}}]}
    original = mgr.broker.gtt_status
    mgr.broker.gtt_status = lambda gid, _t=t: (original(gid) if gid == _t.gtt_id else {"status": "active"})
    run(mgr._check_gtts())
    mgr.broker.gtt_status = original
    fake.fill(oid, t.filled_quantity, price)
    run(mgr._check_exits())


def test_within_freeze_limit_is_one_order(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, LOTS_PER_TRADE=27)
    fake = FakeKite()
    mgr = make(s2, fake)
    t = run(mgr.handle_message(SIG.format(180)))
    assert len(fake.placed) == 1 and fake.placed[0]["quantity"] == 27 * 75 and t.group_id is None


def test_nifty_60_lots_split_27_27_6_and_combined_result(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, LOTS_PER_TRADE=60)
    fake = FakeKite()
    mgr = make(s2, fake)
    sent = _alerts(mgr)

    async def go():
        t = await mgr.handle_message(SIG.format(180), "n:1")
        await asyncio.sleep(0)
        return t
    first = run(go())
    assert [p["quantity"] for p in fake.placed] == [27 * 75, 27 * 75, 6 * 75]
    assert all(p["trigger_price"] == 180 and p["price"] == 182 for p in fake.placed)   # buffer 2 in tests
    assert len({p["tag"] for p in fake.placed}) == 3
    entry_alerts = [m for m in sent if "ENTRY_PENDING" in m]
    assert len(entry_alerts) == 1 and "60 lots in 3 orders (27 + 27 + 6 lots)" in entry_alerts[0]
    slices = mgr._group(first)
    assert [t.slice_no for t in slices] == [1, 2, 3] and {t.group_id for t in slices} == {first.id}

    for t in slices:
        fake.fill(t.entry_order_id, t.quantity, 181)
    fake.ltp_value = 182
    run(mgr._check_entries())
    assert [g["orders"][0]["quantity"] for g in fake.gtts] == [27 * 75, 27 * 75, 6 * 75]
    slices = mgr._group(first)
    for i, t in enumerate(slices):
        _exit_slice(fake, mgr, t, f"x{i}", 191)
    run(asyncio.sleep(0))
    closed = [m for m in sent if "TARGET HIT" in m]
    assert len(closed) == 1 and "(3 orders, 4500 qty)" in closed[0] and "+\u20b945,000.00" in closed[0]
    assert "1 closed: 1W / 0L" in closed[0]
    assert mgr.day_pnl()["trades"] == 1


def test_sensex_120_lots_split_50_50_20_on_bfo(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, SENSEX_LOTS_PER_TRADE=120)
    fake = _sensex_fake()
    mgr = make(s2, fake)
    run(mgr.handle_message("Sensex 85000CE Good Above @ 250 Sl : 230"))
    assert [p["quantity"] for p in fake.placed] == [1000, 1000, 400]
    assert all(p["exchange"] == "BFO" for p in fake.placed)


def test_split_call_sl_update_applies_to_all_slices_with_one_alert(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, LOTS_PER_TRADE=30)
    fake = FakeKite()
    mgr = make(s2, fake)
    sent = _alerts(mgr)

    async def go():
        t = await mgr.handle_message(SIG.format(180), 1)
        await mgr.handle_message("Nifty 23500PE Good Above @ 180 Sl : 165", 2)
        await asyncio.sleep(0)
        return t
    t = run(go())
    assert [x.stoploss for x in mgr._group(t)] == [165, 165]
    upd = [m for m in sent if "ORDER UPDATED" in m]
    assert len(upd) == 1 and "all 2 orders" in upd[0]


def test_split_call_new_entry_replaces_all_slices(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, LOTS_PER_TRADE=30)
    fake = FakeKite()
    mgr = make(s2, fake)
    t = run(mgr.handle_message(SIG.format(180), 1))
    first_ids = [x.entry_order_id for x in mgr._group(t)]
    run(mgr.handle_message(SIG.format(185), 2))
    assert sorted(fake.cancelled) == sorted(first_ids)
    assert all(x.status == Status.REPLACED for x in mgr._group(t))
    assert [p["trigger_price"] for p in fake.placed[-2:]] == [185, 185]


def test_split_call_partial_slices_and_mixed_exits(clock, settings, monkeypatch, tmp_path):
    s2 = _big(settings, monkeypatch, tmp_path, LOTS_PER_TRADE=30)
    fake = FakeKite()
    mgr = make(s2, fake)
    sent = _alerts(mgr)
    t = run(mgr.handle_message(SIG.format(180)))
    s1, s2_ = mgr._group(t)
    fake.fill(s1.entry_order_id, s1.quantity, 181)
    fake.ltp_value = 182
    run(mgr._check_entries())                       # slice 1 protected, slice 2 still waiting
    clock.now = clock.now.replace(hour=15, minute=15)
    run(mgr._check_entries())
    run(mgr._check_entries())                       # slice 2 cancelled at cutoff
    assert mgr.store.trades[s2_.id].status == Status.NO_FILL
    assert not [m for m in sent if "TARGET HIT" in m or "STOPLOSS HIT" in m]   # slice 1 still open
    _exit_slice(fake, mgr, mgr.store.trades[s1.id], "y1", 157)
    run(asyncio.sleep(0))
    closed = [m for m in sent if "STOPLOSS HIT" in m]
    assert len(closed) == 1 and "(1 orders, 2025 qty)" in closed[0]


def test_freeze_defaults(tmp_path, monkeypatch, settings):
    s2 = load_settings(tmp_path / "none.env")
    assert s2.for_underlying("NIFTY").max_lots_per_order == 27
    assert s2.for_underlying("SENSEX").max_lots_per_order == 50
