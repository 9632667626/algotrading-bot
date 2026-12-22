"""Order size from free funds."""

import datetime as dt

import pytest

from algobot.brokers import KiteBroker, PaperBroker
from algobot.config import load_settings
from algobot import trade_manager as tm_mod
from algobot.store import Status
from tests_algobot.test_algobot import TODAY, FakeKite, make, row, run, clock, settings  # noqa: F401

CE = "Nifty 25650CE\nGood Above @ 160\nSl : 140"
PE = "Nifty 25500PE\nGood Above @ 160\nSl : 140"
LOT = 65


def cost(lots, price):      # what the bot reserves for one order
    return lots * LOT * price * 1.001 + 25


class FundsKite(FakeKite):
    """Blocks money for open orders and positions, like Kite."""

    def __init__(self, cash):
        super().__init__()
        self.cash, self.collateral = cash, 0
        exp = TODAY + dt.timedelta(days=1)
        self.instrument_rows["NFO"] = [row("NIFTY", 25650, "CE", exp, lot=LOT, sym="CE"),
                                       row("NIFTY", 25500, "PE", exp, lot=LOT, sym="PE")]
        self.instrument_rows["BFO"] = [row("SENSEX", 81000, "PE", exp, exch="BFO", lot=20, sym="SX")]
        self.prices = {"CE": 150.0, "PE": 150.0, "SX": 200.0}

    def ltp(self, keys):
        keys = [keys] if isinstance(keys, str) else keys
        return {k: {"last_price": self.prices[k.split(":")[1]]} for k in keys}

    def margins(self, segment):
        assert segment == "equity"
        used = 0
        for oid, o in self.order_state.items():
            p = self.placed[int(oid) - 100]
            if o["status"] in ("CANCELLED", "REJECTED"):
                used += o["filled_quantity"] * p["price"]
            else:
                used += p["quantity"] * p["price"]
        return {"net": self.cash + self.collateral - used, "available": {"collateral": self.collateral}}

    def lots(self):
        return [(p["tradingsymbol"], p["quantity"] // LOT) for p in self.placed]


@pytest.fixture
def ten(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("LOTS_PER_TRADE", "10")
    monkeypatch.setenv("ABOVE_TRIGGER_ACTION", "market")
    s = load_settings(tmp_path / "none.env")
    assert s.validate() == []
    return s


def tick(mgr):
    run(mgr._check_entries())


def get(mgr, t):
    return mgr.store.trades[t.id]


def test_10_lots_configured_funds_for_7(clock, ten):
    fake = FundsKite(cost(7, 162) + 500)
    t = run(make(ten, fake).handle_message(CE, 1))
    assert t.status == Status.ENTRY_PENDING and fake.lots() == [("CE", 7)]
    assert t.requested_lots == 10 and "7 of 10 lots" in t.note


def test_full_funds_places_10(clock, ten):
    fake = FundsKite(cost(10, 162) + 1)
    t = run(make(ten, fake).handle_message(CE, 1))
    assert fake.lots() == [("CE", 10)] and t.requested_lots is None


def test_one_rupee_short_drops_one_lot(clock, ten):
    fake = FundsKite(cost(10, 162) - 1)
    run(make(ten, fake).handle_message(CE, 1))
    assert fake.lots() == [("CE", 9)]


def test_no_funds_for_one_lot_is_skipped(clock, ten):
    fake = FundsKite(5000)
    t = run(make(ten, fake).handle_message(CE, 1))
    assert t.status == Status.SKIPPED and "not enough funds" in t.note and not fake.placed


def test_minimum_lots_and_reserve(clock, ten):
    ten.min_lots_per_trade = 8
    assert run(make(ten, FundsKite(cost(7, 162) + 500)).handle_message(CE, 1)).status == Status.SKIPPED
    ten.min_lots_per_trade = 1
    ten.funds_reserve = cost(3, 162)
    fake = FundsKite(cost(10, 162) + 100)
    run(make(ten, fake).handle_message(CE, 2))
    assert fake.lots() == [("CE", 7)]


def test_collateral_is_not_counted(clock, ten):
    fake = FundsKite(cost(7, 162) + 500)
    fake.collateral = 1_000_000
    run(make(ten, fake).handle_message(CE, 1))
    assert fake.lots() == [("CE", 7)]


def test_funds_unreadable_places_full_and_lets_kite_decide(clock, ten):
    fake = FundsKite(0)
    fake.margins = lambda seg: (_ for _ in ()).throw(TimeoutError())
    run(make(ten, fake).handle_message(CE, 1))
    assert fake.lots() == [("CE", 10)]


# ------------------------------------------------------------- CE and PE together: no watching
def test_second_call_skipped_when_first_order_holds_the_money(clock, ten):
    fake = FundsKite(cost(10, 162) + 500)
    mgr = make(ten, fake)
    ce = run(mgr.handle_message(CE, 1)); pe = run(mgr.handle_message(PE, 2))
    assert fake.lots() == [("CE", 10)] and not fake.cancelled
    assert get(mgr, ce).status == Status.ENTRY_PENDING and pe.status == Status.SKIPPED


def test_second_call_gets_the_lots_left(clock, ten):
    fake = FundsKite(cost(10, 162) + cost(4, 162) + 100)
    mgr = make(ten, fake)
    run(mgr.handle_message(CE, 1)); run(mgr.handle_message(PE, 2))
    assert fake.lots() == [("CE", 10), ("PE", 4)] and not fake.cancelled


def test_funds_for_both_places_both(clock, ten):
    fake = FundsKite(2 * cost(10, 162) + 500)
    mgr = make(ten, fake)
    run(mgr.handle_message(CE, 1)); run(mgr.handle_message(PE, 2))
    assert fake.lots() == [("CE", 10), ("PE", 10)]
    assert all(p["order_type"] == "SL" and p["price"] == 162 for p in fake.placed)


def test_reduced_order_is_protected_for_the_filled_lots(clock, ten):
    fake = FundsKite(cost(7, 162) + 500)
    mgr = make(ten, fake)
    t = run(mgr.handle_message(CE, 1))
    fake.fill(t.entry_order_id, 7 * LOT, 161); fake.prices["CE"] = 161
    tick(mgr)
    assert get(mgr, t).status == Status.PROTECTED and fake.gtts[0]["orders"][0]["quantity"] == 7 * LOT


def test_split_uses_affordable_lots(clock, ten):
    ten.lots_per_trade = 40
    fake = FundsKite(cost(30, 162) + 100)
    t = run(make(ten, fake).handle_message(CE, 1))
    assert fake.lots() == [("CE", 27), ("CE", 3)] and t.requested_lots == 40


def test_new_price_waits_for_kite_to_free_the_old_orders_money(clock, ten, monkeypatch):
    fake = FundsKite(cost(10, 162) + 500)
    mgr = make(ten, fake)
    run(mgr.handle_message(CE, 1))
    real, calls = fake.margins, []

    def lagging(seg):
        calls.append(1)
        m = real(seg)
        return {**m, "net": 500.0} if len(calls) < 3 else m
    fake.margins = lagging
    async def no_wait(_): pass
    monkeypatch.setattr(tm_mod.asyncio, "sleep", no_wait)
    run(mgr.handle_message(CE.replace("160", "155"), 2))
    assert fake.lots() == [("CE", 10), ("CE", 10)] and len(calls) == 3


def test_paper_mode_with_simulated_funds(clock, ten):
    ten.trade_mode = "paper"
    fake = FundsKite(0)
    market = KiteBroker.__new__(KiteBroker); market.kite = fake
    mgr = make(ten, fake, broker=PaperBroker(market, funds=cost(7, 162) + 500))
    ce = run(mgr.handle_message(CE, 1)); pe = run(mgr.handle_message(PE, 2))
    fake.prices["CE"] = 160.5
    tick(mgr)
    assert get(mgr, ce).filled_quantity == 7 * LOT and pe.status == Status.SKIPPED and not fake.placed
