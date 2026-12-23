"""'Avoid All', 'Typing mistake' and buying 1 point above the call's price."""

import asyncio
import datetime as dt

import pytest

from algobot.premium_tracker import PremiumTracker
from algobot.db import PremiumRepository
from algobot.signal_parser import parse_avoid, parse_exit, parse_mistake, parse_signal
from algobot.store import Status
from tests_algobot.test_algobot import TODAY, row, run, settings  # noqa: F401
from tests_algobot.test_exit_message import LOT, _clock, clock, env  # noqa: F401

CE = "Small Qty ! Risky\n\nNifty 25650 ce\n\nGood Above @ 160\nSl : 140"
PE = "Nifty 25500Pe\n\nGood Above @ 120\n\nSl : 100"
SX = "Sensex 74400CE\nGood Above @ 250\nSl : 210"
F = frozenset


# ------------------------------------------------------------- wording
@pytest.mark.parametrize("text,und,strikes,types", [
    ("Avoid All", (), (), ()), ("avoid", (), (), ()), ("AVOID!!", (), (), ()), ("Avoid all calls", (), (), ()),
    ("Avoid this call", (), (), ()), ("Aviod", (), (), ()), ("Plz avoid", (), (), ()), ("Ignore", (), (), ()), ("Ignore Sensex", ("SENSEX",), (), ()), ("Avoid Risky", (), (), ()),
    ("Avoid Sensex", ("SENSEX",), (), ()), ("Sensex avoid", ("SENSEX",), (), ()), ("avoid nifty", ("NIFTY",), (), ()),
    ("Nifty Avoid", ("NIFTY",), (), ()), ("Avoid CE", (), (), ("CE",)), ("PE avoid", (), (), ("PE",)),
    ("Avoid Nifty PE", ("NIFTY",), (), ("PE",)), ("Avoid 25650 ce", (), (25650,), ("CE",)),
    ("Nifty 25650CE avoid", ("NIFTY",), (25650,), ("CE",)), ("Avoid Nifty and Sensex", ("NIFTY", "SENSEX"), (), ()),
    ("Avoid Nifty, hold Sensex", ("NIFTY",), (), ()), ("Hold Sensex. Avoid Nifty", ("NIFTY",), (), ()),
    ("Avoid Bank Nifty", ("BANKNIFTY",), (), ()),
])
def test_avoid_wordings(text, und, strikes, types):
    a = parse_avoid(text)
    assert (a.underlyings, a.strikes, a.option_types) == (F(und), F(strikes), F(types))
    assert parse_exit(text) is None or text == "Avoid Risky"


@pytest.mark.parametrize("text", ["Avoid big quantity", "Ignore the news", "Ignore SL", "Avoid overtrading", "Don't avoid", "Avoid exit", "Avoid mistakes",
                                  "Avoid loss", "Avoid if below 150", "Should we avoid?", "Holding Follow SL", CE, "", None])
def test_not_an_avoid(text):
    assert parse_avoid(text) is None


@pytest.mark.parametrize("text", ["Typing mistake", "typing mistake", "Mistake", "mistake!", "Typing Mistake\nNew call soon", "Typo",
                                  "Sorry typing mistake", "Typing error", "Sent by mistake", "Type mistake", "Mistake\n" + CE])
def test_mistake_wordings(text):
    assert parse_mistake(text)


@pytest.mark.parametrize("text", ["No mistake", "Don't repeat the same mistake", "Avoid mistakes", "Biggest mistake", CE, "Any mistake?",
                                  "One mistake traders make is holding a losing position for far too long", "", None])
def test_not_a_mistake(text):
    assert not parse_mistake(text)


# ------------------------------------------------------------- entry 1 point above
@pytest.fixture
def bot(env):
    env.s.entry_trigger_offset, env.s.entry_limit_buffer, env.s.above_trigger_action = 1.0, 1.0, "market"
    exp = TODAY + dt.timedelta(days=1)
    env.fake.instrument_rows["BFO"] = [row("SENSEX", 74400, "CE", exp, exch="BFO", lot=20, sym="SX")]
    env.fake.prices.update(CE=150.0, PE=110.0, SX=240.0)
    env.n = 0

    def post(text, chat="c", reply=None):
        env.n += 1
        return env.say(text, f"{chat}:{env.n}", reply)
    env.post = post

    def fill(t, price):
        env.fake.prices[t.tradingsymbol] = price
        for x in env.mgr._group(env.get(t)):
            env.fake.fill(x.entry_order_id, x.quantity, price)
        run(env.mgr._check_entries())
        assert env.get(t).status == Status.PROTECTED
    env.fillup = fill
    env.st = lambda *ts: [env.get(t).status for t in ts]
    return env


def test_above_160_triggers_at_161(bot):
    t = bot.post(CE)
    o = bot.fake.placed[0]
    assert (o["trigger_price"], o["price"], o["order_type"]) == (161, 162, "SL")
    assert bot.get(t).entry_trigger == 160 and "trigger 161" in bot.sent[-1]


def test_price_between_160_and_161_waits_for_161(bot):
    bot.fake.prices["CE"] = 160.5; bot.post(CE)
    assert bot.fake.placed[0]["order_type"] == "SL" and bot.fake.placed[0]["trigger_price"] == 161


@pytest.mark.parametrize("ltp,bought", [(161, True), (170, True), (170.5, False)])
def test_too_high_is_still_10_points_from_the_calls_price(bot, ltp, bought):
    bot.fake.prices["CE"] = ltp
    t = bot.post(CE)
    assert (t.status == Status.ENTRY_PENDING and t.market_entry) if bought else t.status == Status.SKIPPED


def test_sl_and_target_after_the_fill(bot):
    t = bot.post(CE); bot.fillup(t, 161)
    assert bot.fake.gtts[0]["trigger_values"] == [139, 171]


def test_repost_is_still_a_duplicate_and_sensex_too(bot):
    bot.post(CE); bot.post(CE); bot.post(SX)
    assert [o["trigger_price"] for o in bot.fake.placed] == [161, 251]


def test_tracker_counts_unbought_calls_from_161(bot):
    bot.fake.margins = lambda seg: {"net": 10.0}
    tr = PremiumTracker(bot.s, bot.mgr.broker, bot.mgr.resolver, bot.mgr.store, PremiumRepository(bot.mgr.store.db, "live"))
    bot.post(CE); run(tr.check())
    bot.fake.prices["CE"] = 160.5; run(tr.check())
    assert tr.repo.for_day(TODAY.isoformat())[0]["status"] == "WAITING"
    bot.fake.prices["CE"] = 175; run(tr.check())
    r = tr.repo.for_day(TODAY.isoformat())[0]
    assert r["start_price"] == 161 and r["highest_points"] == 14


# ------------------------------------------------------------- avoid
def test_avoid_all_discards_every_waiting_call(bot):
    ts = [bot.post(x) for x in (CE, PE, SX)]
    bot.post("Avoid All")
    assert bot.st(*ts) == [Status.SKIPPED] * 3 and len(bot.fake.cancelled) == 3
    assert "Discarded, order cancelled: NIFTY 25650 CE @ 160, NIFTY 25500 PE @ 120, SENSEX 74400 CE @ 250" in bot.sent[-1]
    assert len([m for m in bot.sent if "AVOID MESSAGE" in m]) == 1 and not any("SKIPPED" in m for m in bot.sent)


@pytest.mark.parametrize("text,gone", [("Avoid Sensex", "SX"), ("Sensex avoid", "SX"), ("Avoid PE", "PE"), ("Avoid 25650CE", "CE")])
def test_only_the_named_call_is_discarded(bot, text, gone):
    ts = {"CE": bot.post(CE), "PE": bot.post(PE), "SX": bot.post(SX)}
    bot.post(text)
    assert {k for k, t in ts.items() if bot.get(t).status == Status.SKIPPED} == {gone}


def test_avoid_nifty_discards_both_nifty_calls(bot):
    ts = [bot.post(x) for x in (CE, PE, SX)]
    bot.post("Nifty avoid")
    assert bot.st(*ts) == [Status.SKIPPED, Status.SKIPPED, Status.ENTRY_PENDING]


def test_calls_after_avoid_are_traded_even_the_same_one(bot):
    bot.post(CE); bot.post("Avoid"); t = bot.post(CE)
    assert bot.st(t) == [Status.ENTRY_PENDING] and len(bot.fake.placed) == 2


def test_already_bought_call_is_kept_and_alerted(bot):
    ce, pe = bot.post(CE), bot.post(PE); bot.fillup(ce, 161)
    bot.post("Avoid all")
    assert bot.st(ce, pe) == [Status.PROTECTED, Status.SKIPPED] and not bot.fake.sells() and not bot.fake.deleted
    assert "ALREADY BOUGHT, NOT sold: NIFTY 25650 CE" in bot.sent[-1]


def test_avoid_with_risky_never_sells_the_live_call(bot):
    ce = bot.post(CE); bot.fillup(ce, 161)
    bot.post("Avoid, risky")
    assert not bot.fake.sells()


def test_avoid_and_exit_together_do_both(bot):
    ce, pe = bot.post(CE), bot.post(PE); bot.fillup(ce, 161)
    bot.post("Avoid all.\nExit now")
    assert bot.st(ce, pe) == [Status.EXITING, Status.SKIPPED]


def test_avoid_repeating_the_call_does_not_buy_it(bot):
    ce, pe = bot.post(CE), bot.post(PE)
    bot.post("Avoid\n" + CE)
    assert bot.st(ce, pe) == [Status.SKIPPED, Status.ENTRY_PENDING] and len(bot.fake.placed) == 2


def test_avoid_as_reply_and_other_channel_and_nothing_to_do(bot):
    ce, pe = bot.post(CE), bot.post(PE)
    bot.post("Avoid", chat="other")
    assert bot.st(ce, pe) == [Status.ENTRY_PENDING] * 2 and "No waiting or running call" in bot.sent[-1]
    bot.post("Avoid", reply="c:1")
    assert bot.st(ce, pe) == [Status.SKIPPED, Status.ENTRY_PENDING]


def test_filled_during_the_cancel_gets_its_sl(bot):
    ce = bot.post(CE); bot.fake.prices["CE"] = 161
    bot.fake.cancel_order = lambda variety, order_id: bot.fake.fill(order_id, LOT, 161)
    bot.post("Avoid all"); run(bot.mgr._check_entries())
    assert bot.st(ce) == [Status.PROTECTED] and len(bot.fake.gtts) == 1 and "ALREADY BOUGHT" in bot.sent[-1]


def test_cancel_not_confirmed_is_an_urgent_alert(bot, monkeypatch):
    from algobot import trade_manager as tm
    monkeypatch.setattr(tm, "REPLACE_CANCEL_WAIT_SECONDS", 0)
    bot.post(CE)
    bot.fake.cancel_order = lambda variety, order_id: (_ for _ in ()).throw(TimeoutError())
    bot.post("Avoid all")
    assert "ACTION NEEDED: could not confirm the cancel of NIFTY 25650 CE" in bot.sent[-1]


def test_split_call_is_discarded_as_one(bot):
    bot.s.lots_per_trade = 30
    bot.s.overrides = {"NIFTY": {"max_lots_per_order": 27}}
    t = bot.post(CE); bot.post("Avoid")
    assert len(bot.fake.cancelled) == 2 and {x.status for x in bot.mgr._group(bot.get(t))} == {Status.SKIPPED}
    assert bot.sent[-1].count("NIFTY 25650 CE") == 1


# ------------------------------------------------------------- typing mistake
def test_next_call_replaces_the_previous_one(bot):
    pe, ce = bot.post(PE), bot.post(CE)
    bot.post("Typing mistake")
    assert bot.st(pe, ce) == [Status.ENTRY_PENDING, Status.SKIPPED]             # only the previous call
    new = bot.post(CE.replace("25650", "25500").replace("ce", "pe").replace("160", "125").replace("140", "105"))
    assert "next call will replace it" in " ".join(bot.sent)
    assert bot.st(new) == [Status.ENTRY_PENDING] and bot.fake.placed[-1]["trigger_price"] == 126
    d = bot.mgr.store.db.query("select decision, decision_reason from signals order by id")
    assert d[2]["decision"] == "MISTAKE" and "typing mistake" in d[3]["decision_reason"]


def test_mistake_and_corrected_call_in_one_message(bot):
    old = bot.post(CE)
    new = bot.post("Typing mistake\n" + CE.replace("160", "165"))
    assert bot.st(old, new) == [Status.SKIPPED, Status.ENTRY_PENDING] and bot.fake.placed[-1]["trigger_price"] == 166


def test_already_bought_same_option_is_corrected_not_bought_again(bot):
    ce = bot.post(CE); bot.fillup(ce, 161)
    bot.fake.modify_gtt = lambda **k: None
    bot.post("mistake")
    assert "ALREADY BOUGHT" in bot.sent[-1]
    assert bot.post(CE.replace("160", "158").replace("140", "150")) is None
    assert len(bot.fake.placed) == 1 and bot.get(ce).stoploss == 150
    bot.post(CE.replace("160", "158").replace("140", "150"))                     # the corrected call posted again
    assert len(bot.fake.placed) == 1


def test_already_bought_other_option_keeps_its_sl_and_new_call_is_traded(bot):
    ce = bot.post(CE); bot.fillup(ce, 161)
    bot.post("Typing mistake"); pe = bot.post(PE)
    assert bot.st(ce, pe) == [Status.PROTECTED, Status.ENTRY_PENDING] and not bot.fake.sells()


def test_correction_is_used_once_and_only_same_channel(bot):
    ce = bot.post(CE); bot.fillup(ce, 161); bot.post("Mistake")
    bot.post(CE.replace("160", "155"), chat="other")
    assert len(bot.fake.placed) == 2                                             # other channel: an ordinary call
    bot.fake.modify_gtt = lambda **k: None
    bot.post(CE.replace("140", "145"))
    assert bot.get(ce).stoploss == 145 and len(bot.fake.placed) == 2


def test_mistake_with_no_earlier_call(bot):
    bot.post("Typing mistake"); t = bot.post(CE)
    assert bot.st(t) == [Status.ENTRY_PENDING]


def test_switches(bot):
    bot.s.avoid_on_message = bot.s.mistake_on_message = False
    t = bot.post(CE); bot.post("Avoid all"); bot.post("Typing mistake")
    assert bot.st(t) == [Status.ENTRY_PENDING]


def test_monitor_does_not_interfere(bot):
    t = bot.post(CE)

    async def go():
        async def poll():
            for _ in range(40):
                await bot.mgr._check_entries(); await asyncio.sleep(0)
        await asyncio.gather(poll(), bot.mgr.handle_message("Avoid all", "c:99"), poll())
    run(go())
    assert bot.st(t) == [Status.SKIPPED] and bot.get(t).note == "discarded: channel said avoid"


def test_real_messages_of_23_december(bot):
    sensex = "Sensex 74400ce\n\nGood Above @ {}\n\nSl : {}"          # the day's calls, at this test's strike
    a, b, c = (bot.post(sensex.format(*x)) for x in ((370, 330), (375, 335), (320, 300)))
    assert bot.st(a, b, c) == [Status.REPLACED, Status.REPLACED, Status.ENTRY_PENDING]
    assert bot.fake.placed[-1]["trigger_price"] == 321
    bot.post("Ignore")
    assert bot.st(c) == [Status.SKIPPED] and len(bot.fake.cancelled) == 3
    bot.post("Avoid")
    assert "No waiting or running call" in bot.sent[-1] and not bot.fake.sells()
