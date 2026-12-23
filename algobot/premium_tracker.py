"""Records how far the premium of EVERY call went before it fell back to the stop-loss.

Every call read from Telegram is followed, whether the bot bought it or not (skipped for funds, price
too high, order never filled, ...), so the results show what a different target would have earned.

    WAITING -> the premium reaches the entry (or the bot buys) -> TRACKING -> SL touched, or market close

Tracking carries on after the target is hit and the trade is closed. One easy to read row per call is
kept in the `premium_tracking` table (see db.PremiumRepository).

It only reads prices: it never places, changes or cancels an order, and it runs in its own task so a
problem here can't delay entries or exits. Nothing is lost between checks:
  * the option's high/low of the day shows spikes and dips that happened between two checks
  * after a longer gap (restart, no internet) Kite's 1-minute candles are read for the missing time
  * errors are retried forever; if prices can't be read for a few minutes you get a Telegram alert
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from .config import EXCHANGE_FOR_DEFAULT_TICK, Settings, now_ist
from .instruments import Instrument, InstrumentResolver
from .store import Status, Trade

logger = logging.getLogger(__name__)

WAITING, TRACKING = "WAITING", "TRACKING"                         # still running
SL_HIT, MARKET_CLOSE = "SL_HIT", "MARKET_CLOSE"                   # complete results
ENTRY_NOT_REACHED, INCOMPLETE, NOT_TRACKED = "ENTRY_NOT_REACHED", "INCOMPLETE", "NOT_TRACKED"
OPEN = (WAITING, TRACKING)

GAP_SECONDS = 90              # longer than this without a check: read the minute candles in between
FAIL_ALERT_SECONDS = 180
CLOSE_GRACE = dt.timedelta(minutes=10)   # keep trying this long after market close for a last price


def _hms(value: dt.datetime) -> str:
    return f"{value:%H:%M:%S}"


class PremiumTracker:
    def __init__(self, settings: Settings, broker, resolver: InstrumentResolver | None, store, repo, notify=None):
        self.s = settings
        self.broker = broker
        self.resolver = resolver
        self.store = store
        self.repo = repo
        self.notify = notify            # async fn(text) for Telegram alerts
        self._task: asyncio.Task | None = None
        self._failing_since: dt.datetime | None = None
        self._alerted = False

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if not self.s.track_premium:
            logger.warning("Premium tracking is OFF (TRACK_PREMIUM=false)")
            return
        if self.resolver is None or not getattr(self.broker, "has_prices", True):
            logger.warning("Premium tracking is off: no live Kite prices")
            return
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.check()
                await self._health(None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Premium tracking check failed (will retry): %s", exc, exc_info=True)
                await self._health(exc)
            await asyncio.sleep(self.s.premium_track_seconds)

    async def _health(self, error: Exception | None) -> None:
        now, text = now_ist(), None
        if error is None:
            if self._alerted:
                text = "\u2705 Premium tracking is working again. The missing time is filled in from Kite's candles."
            self._failing_since, self._alerted = None, False
        else:
            self._failing_since = self._failing_since or now
            if not self._alerted and (now - self._failing_since).total_seconds() >= FAIL_ALERT_SECONDS:
                self._alerted = True
                text = f"\u26a0\ufe0f Premium tracking can't read prices from Kite ({error}). Still retrying."
        if text and self.notify:
            try:
                await self.notify(text)
            except Exception:
                logger.warning("Could not send tracking alert", exc_info=True)

    # ------------------------------------------------------------------ one check
    async def check(self) -> None:
        now = now_ist()
        day = now.date().isoformat()
        self._close_old(day)
        rows = self.repo.for_day(day)
        self._add_new_calls(rows, day)
        trades = self._trades(day)

        for row in rows:
            before = dict(row)
            try:
                if row["status"] in OPEN and not row["tradingsymbol"]:
                    await self._find_option(row)
                self._copy_trade(row, [t for i in self._ids(row) for t in trades.get(i, [])])
            except Exception:
                logger.warning("Premium tracking: could not update %s (will retry)", row["call"], exc_info=True)
            self._save(row, before)

        active = [r for r in rows if r["status"] in OPEN]
        if not active or now.time() < self.s.market_open:
            return
        # An exit order being filled needs Kite's price requests more than we do; this lasts seconds
        # and the day's high/low lets the next check catch up.
        if any(t.status == Status.EXITING and t.mode == self.s.trade_mode for t in self.store.active()):
            return
        insts = {self._key(r): self._instrument(r) for r in active if r["tradingsymbol"]}
        quotes, error = {}, None
        if insts:
            try:
                quotes = await asyncio.to_thread(self.broker.day_quotes, list(insts.values()))
            except Exception as exc:
                error = exc
        closing = now.time() >= self.s.market_close
        for row in active:
            before = dict(row)
            try:
                quote = quotes.get(self._key(row))
                fresh = bool(quote) and quote.get("traded_on") in (None, day)   # not yesterday's price
                if fresh:
                    await self._fill_gap(row, now)
                    if row["status"] in OPEN:
                        self._apply(row, quote, now)
                late = now >= dt.datetime.combine(now.date(), self.s.market_close, tzinfo=now.tzinfo) + CLOSE_GRACE
                if row["status"] in OPEN and closing and (fresh or late):
                    self._finish(row, MARKET_CLOSE if row["status"] == TRACKING else ENTRY_NOT_REACHED, _hms(now))
            except Exception:
                logger.warning("Premium tracking: could not check %s (will retry)", row["call"], exc_info=True)
            self._save(row, before)
        if error:
            raise error

    # ------------------------------------------------------------------ calls and trades
    @staticmethod
    def _ids(row: dict) -> list[int]:
        return [int(i) for i in (row["signal_ids"] or "").split(",") if i]

    def _add_new_calls(self, rows: list[dict], day: str) -> None:
        known = {i for r in rows for i in self._ids(r)}
        for sig in self.repo.signals(day):
            if sig["id"] in known:
                continue
            same = next((r for r in rows if r["status"] in OPEN and r["underlying"] == sig["underlying"]
                         and r["strike"] == sig["strike"] and r["option_type"] == sig["option_type"]
                         and abs(r["signal_entry"] - sig["entry"]) < 1e-6), None)
            if same:      # the call was posted again, maybe with a new SL or target
                before = dict(same)
                same["signal_ids"] += f",{sig['id']}"
                self._levels(same, sig["stoploss"], sig["target"] or same["target"])
                self._save(same, before)
                continue
            row = self.repo.blank()
            row.update(call_id=f"{self.s.trade_mode}-{sig['id']}", signal_ids=str(sig["id"]), day=day,
                       mode=self.s.trade_mode, underlying=sig["underlying"], strike=sig["strike"],
                       option_type=sig["option_type"], call=f"{sig['underlying']} {sig['strike']} {sig['option_type']}",
                       call_time=sig["received_at"][11:19], signal_entry=sig["entry"], status=WAITING,
                       bot_bought="NO", target_hit="NO")
            self._levels(row, sig["stoploss"], sig["target"])
            if row["call_time"] >= f"{self.s.market_close:%H:%M:%S}":
                self._finish(row, NOT_TRACKED, row["call_time"])
            rows.append(row)
            self._save(row, {})
            logger.info("Following the premium of %s (entry %g, SL %g)", row["call"], sig["entry"], sig["stoploss"])

    def _levels(self, row: dict, stoploss: float, target: float | None) -> None:
        p = self.s.for_underlying(row["underlying"])
        row["stoploss"], row["sl_trigger"] = stoploss, round(stoploss - p.sl_trigger_offset, 2)
        row["target"] = target
        if target is None and row["start_price"] is not None:
            row["target"] = round(row["start_price"] + p.target_points, 2)

    def _entry(self, row: dict) -> float:
        """Where the bot buys this call: "above 160" -> 161."""
        return row["signal_entry"] + self.s.for_underlying(row["underlying"]).entry_trigger_offset

    async def _find_option(self, row: dict) -> None:
        inst = await asyncio.to_thread(self.resolver.resolve, row["underlying"], row["strike"], row["option_type"])
        row["tradingsymbol"], row["exchange"] = inst.tradingsymbol, inst.exchange
        row["instrument_token"], row["lot_size"] = inst.instrument_token, inst.lot_size

    def _trades(self, day: str) -> dict[int, list[Trade]]:
        out: dict[int, list[Trade]] = {}
        for t in list(self.store.trades.values()):
            if t.mode == self.s.trade_mode and t.signal_id is not None and t.created_at[:10] == day:
                out.setdefault(t.signal_id, []).append(t)
        return out

    @staticmethod
    def _key(row: dict) -> str:
        return f"{row['exchange']}:{row['tradingsymbol']}"

    @staticmethod
    def _instrument(row: dict) -> Instrument:
        return Instrument(tradingsymbol=row["tradingsymbol"], exchange=row["exchange"], lot_size=row["lot_size"] or 1,
                          tick_size=EXCHANGE_FOR_DEFAULT_TICK, expiry=now_ist().date())

    def _begin(self, row: dict, price: float, at: str) -> None:
        row.update(status=TRACKING, start_price=price, started_at=at, highest_premium=price, highest_at=at,
                   target_hit="NO", target_hit_at=None, ended_at=None)
        if row["target"] is None:
            row["target"] = round(price + self.s.for_underlying(row["underlying"]).target_points, 2)

    def _copy_trade(self, row: dict, trades: list[Trade]) -> None:
        """What the bot itself did with this call: real buy price, SL/target, exit and P&L."""
        filled = [t for t in trades if t.filled_quantity and t.avg_fill_price]
        if not filled:
            decision = self.repo.decision(self._ids(row)[0]) or {}
            ended = [t.note for t in trades if t.status in (Status.SKIPPED, Status.NO_FILL, Status.REPLACED) and t.note]
            row["not_bought_reason"] = (ended[-1] if ended else None if trades and row["status"] in OPEN
                                        else decision.get("decision_reason") or decision.get("decision"))
            return
        qty = sum(t.filled_quantity for t in filled)
        price = round(sum(t.avg_fill_price * t.filled_quantity for t in filled) / qty, 2)
        filled_at = min(t.filled_at for t in filled)[11:19]
        t = filled[0]
        if row["bot_bought"] != "YES":
            row["bot_bought"], row["not_bought_reason"] = "YES", None
            over = row["status"] not in OPEN and (row["ended_at"] or "") >= filled_at
            if not over:
                high = row["highest_premium"] if (row["highest_at"] or "") >= filled_at else None
                if row["start_price"] is not None and high is None and row["highest_premium"] > price:
                    row["note"] = (f"late fill: from the entry {row['start_price']:g} the call had already reached "
                                   f"{row['highest_premium']:g} ({row['highest_points']:+g} points) at "
                                   f"{row['highest_at'][:5]}, before the bot's order filled")
                self._begin(row, price, filled_at)
                if high and high > price:
                    row["highest_premium"] = high
        row["start_price"], row["quantity"] = price, qty
        row["lots"] = round(qty / (t.lot_size or 1), 2)
        if row["status"] == TRACKING and t.sl_trigger:
            row["stoploss"], row["sl_trigger"], row["target"] = t.stoploss, t.sl_trigger, t.target_price
        if all(x.exit_price is not None for x in filled):
            row["exit_price"] = round(sum(x.exit_price * x.filled_quantity for x in filled) / qty, 2)
            row["exited_at"] = max(x.exited_at for x in filled)[11:19]
            row["exit_reason"] = t.exit_reason
            row["trade_points"] = round(row["exit_price"] - price, 2)
            row["trade_pnl"] = round(sum(x.pnl or 0 for x in filled), 2)
            if row["status"] == TRACKING and all(x.exit_reason in ("STOPLOSS", "IMMEDIATE_SL") for x in filled):
                self._finish(row, SL_HIT, row["exited_at"])
            if row["exit_reason"] in ("TARGET", "IMMEDIATE_TARGET") and row["target_hit"] != "YES":
                row["target_hit"], row["target_hit_at"] = "YES", row["exited_at"]
                row["highest_premium"] = max(row["highest_premium"], row["exit_price"])

    # ------------------------------------------------------------------ prices
    def _apply(self, row: dict, quote: dict, now: dt.datetime) -> None:
        at, ltp, high, low = _hms(now), quote["ltp"], quote.get("high"), quote.get("low")
        first = row["day_high_seen"] is None
        new_high = high if high and not first and high > row["day_high_seen"] else None
        new_low = low if low and row["day_low_seen"] and low < row["day_low_seen"] else None
        row["day_high_seen"], row["day_low_seen"] = high or row["day_high_seen"] or ltp, low or row["day_low_seen"] or ltp
        row["last_premium"], row["last_checked_at"] = ltp, at

        if row["status"] == WAITING:
            entry = self._entry(row)
            if max(ltp, new_high or 0) < entry:
                return
            # Already above the entry when the call came: that price is the fair starting point.
            self._begin(row, max(ltp, entry) if first else entry, at)
            new_low = None                       # that dip can be from before the entry
        sl = row["sl_trigger"]
        sl_hit = ltp <= sl or (new_low is not None and new_low <= sl)
        # New high and SL within the same few seconds: which came first is unknown, so don't claim the high.
        self._raise_to(row, ltp if sl_hit else max(ltp, new_high or 0), at)
        if sl_hit:
            self._finish(row, SL_HIT, at)

    async def _fill_gap(self, row: dict, now: dt.datetime) -> None:
        """Replay Kite's 1-minute candles for a stretch without checks (restart, no connection)."""
        since = max(row["last_checked_at"] or row["call_time"],
                    row["started_at"] or "", f"{self.s.market_open:%H:%M:%S}")
        start = dt.datetime.combine(now.date(), dt.time.fromisoformat(since), tzinfo=now.tzinfo)
        gap = (now - start).total_seconds()
        if gap <= max(GAP_SECONDS, 3 * self.s.premium_track_seconds):
            return
        try:
            candles = await asyncio.to_thread(self.broker.minute_candles, row["instrument_token"], start, now)
        except Exception as exc:
            row["note"] = f"no price data for {since[:5]}-{now:%H:%M}; the day's high/low was used instead"
            logger.warning("Premium tracking: no candles for %s (%s)", row["call"], exc)
            return
        logger.info("Premium tracking: filled %s-%s for %s from %d candles", since[:5], f"{now:%H:%M}", row["call"], len(candles))
        for c in candles:
            when = c["date"]
            if _hms(when) < since:                # the minute that was already partly checked
                continue
            at, entry = _hms(when), self._entry(row)
            if row["status"] == WAITING:
                if c["high"] < entry:
                    continue
                self._begin(row, max(entry, c["open"]), at)
                self._raise_to(row, c["high"], at)
                if c["close"] <= row["sl_trigger"]:
                    self._finish(row, SL_HIT, at)
            elif c["low"] <= row["sl_trigger"]:
                self._finish(row, SL_HIT, at)     # a high in this same minute isn't claimed
            else:
                self._raise_to(row, c["high"], at)
            if row["status"] not in OPEN:
                return

    @staticmethod
    def _raise_to(row: dict, price: float, at: str) -> None:
        if price > row["highest_premium"]:
            row["highest_premium"], row["highest_at"] = price, at
        if row["target_hit"] != "YES" and row["target"] and row["highest_premium"] >= row["target"]:
            row["target_hit"], row["target_hit_at"] = "YES", at

    # ------------------------------------------------------------------ saving
    def _close_old(self, day: str) -> None:
        for row in self.repo.open_before(day):
            self._finish(row, INCOMPLETE, row["last_checked_at"] or row["call_time"])
            self._save(row, {})

    @staticmethod
    def _finish(row: dict, status: str, at: str) -> None:
        row["status"], row["ended_at"] = status, at

    def _save(self, row: dict, before: dict) -> None:
        if row["start_price"] is not None:
            row["highest_points"] = round(row["highest_premium"] - row["start_price"], 2)
            row["highest_percent"] = round(100 * row["highest_points"] / row["start_price"], 1)
        if row["exit_price"] is not None:
            row["points_missed"] = round(max(0.0, row["highest_premium"] - row["exit_price"]), 2)
            row["rupees_missed"] = round(row["points_missed"] * row["quantity"], 2)
        row["summary"] = self.summary(row)
        if row == before:
            return
        self.repo.save(row)
        if row["status"] not in OPEN and before.get("status") != row["status"]:
            logger.info("Premium tracking: %s | %s", row["call"], row["summary"])

    @staticmethod
    def summary(row: dict) -> str:
        status = row["status"]
        if row["start_price"] is None:
            return {WAITING: f"Waiting for the entry {row['signal_entry']:g}",
                    ENTRY_NOT_REACHED: f"Entry {row['signal_entry']:g} was never reached",
                    NOT_TRACKED: "Call came after market close"}.get(
                        status, f"Entry {row['signal_entry']:g} not reached before the bot went off")
        parts = [f"Bought at {row['start_price']:g}" if row["bot_bought"] == "YES"
                 else f"Not bought, entry at {row['start_price']:g}"]
        if row["target_hit"] == "YES":
            parts.append(f"target {row['target']:g} hit at {row['target_hit_at'][:5]}")
        if row["exit_reason"] == "EXIT_MESSAGE":
            parts.append(f"exited at {row['exit_price']:g} on the channel's message at {row['exited_at'][:5]}")
        parts.append(f"highest {row['highest_premium']:g} ({row['highest_points']:+g} points) at {row['highest_at'][:5]}")
        parts.append({SL_HIT: f"then hit SL {row['stoploss']:g} at {(row['ended_at'] or '')[:5]}",
                      MARKET_CLOSE: "SL not hit by market close",
                      INCOMPLETE: "tracking stopped early (bot was off)"}.get(status, "still tracking"))
        return ", ".join(parts) + (f" [{row['note']}]" if row["note"] else "")
