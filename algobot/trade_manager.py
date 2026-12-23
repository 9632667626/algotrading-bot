"""The trade lifecycle from the spec:

signal -> checks (repeat/updated signal, market hours, Kite already has an order/position,
          price already above trigger)
       -> BUY SL-limit entry (trigger = signal price, limit = trigger + buffer)
       -> watch fills -> cancel at cutoff / after a long partial fill
       -> SELL two-leg OCO GTT for the FILLED qty: SL from signal,
          target = signal target, or avg fill + N points if the message has none
       -> watch GTT -> when it triggers, watch the exit order until it fills and the
          position is flat, then mark the trade CLOSED.

Repeat signals for the same strike/type:
  * same entry price as a running trade   -> ignored (repost)
  * new price, earlier entry still pending -> old entry cancelled, new one placed
  * new price, earlier trade already filled -> taken as a second trade

"Avoid All" / "Avoid Nifty" / "Sensex avoid" / "Avoid CE": calls posted before it that aren't bought yet are
discarded. "Typing mistake": the previous call is discarded and the next call replaces it.

"Risky Exit Now @ 160" from the channel: remove the GTT and sell the call it is about at the current price.
If it isn't clear which call is meant, nothing is sold and you get an alert.

STOP (in your Saved Messages or the channel): no new calls until RESUME, also on later days. Orders that aren't
bought yet are cancelled; bought calls keep their SL and target. A command sent while the bot is off is obeyed at start.

Funds: not enough for LOTS_PER_TRADE -> buy as many lots as the free funds cover.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import logging
import uuid

from .brokers import TERMINAL, PaperBroker
from .config import EXCHANGE_FOR_DEFAULT_TICK, Settings, now_ist
from .instruments import EXCHANGE_FOR, Instrument, InstrumentResolver
from .db import SwitchRepository
from .signal_parser import AvoidCall, ExitCall, mentions_exit, parse_avoid, parse_command, parse_exit, parse_mistake, parse_signal
from .store import Status, Trade

logger = logging.getLogger(__name__)

GTT_CHECK_EVERY_SECONDS = 15
REPLACE_CANCEL_WAIT_SECONDS = 10
EXIT_MESSAGE_REASON = "exit message from channel"
DISCARDED = "discarded: "           # starts the note of a call dropped by "avoid" or "typing mistake"
STOP_LOG = "[STOP]"
HOW_TO_RESUME = "Send RESUME (in the channel or your Saved Messages) to start again."
EXIT_LOG = "[RISKY EXIT]"           # every log line about an exit message starts with this
FUNDS_REFRESH_TRIES = 4             # Kite can take a moment to free the money of a cancelled order


class TradeManager:
    def __init__(self, settings: Settings, broker, resolver: InstrumentResolver | None, store,
                 signals=None, events=None):
        """store: TradeRepository (SQLite) or the JSON TradeStore.
        signals / events: SignalRepository / EventRepository, optional (None = not recorded)."""
        self.s = settings
        self.broker = broker
        self.resolver = resolver
        self.store = store
        self.signals = signals
        self.events = events
        self._seen_messages: set = set()
        self._tasks: set[asyncio.Task] = set()
        self._monitor_task: asyncio.Task | None = None
        self._stopping = False
        self._signal_lock = asyncio.Lock()
        self._busy: set[str] = set()    # trades being cancelled/exited right now: the monitor leaves them alone
        db = getattr(store, "db", None)
        self.switch = SwitchRepository(db, settings.trade_mode) if db else None
        self._correcting: dict | None = None   # "typing mistake" seen: the next call replaces this one
        self._cancelled_entry = False   # an entry was just cancelled: Kite may still show its money as used
        self._last_gtt_check = 0.0
        # Set by the Telegram listener once logged in: async fn(text) that sends you a message.
        self.notifier = None

    # ------------------------------------------------------------------ helpers
    @property
    def _offline_paper(self) -> bool:
        return isinstance(self.broker, PaperBroker) and not self.broker.has_prices

    def _mine(self, trade: Trade) -> bool:
        return trade.mode == self.s.trade_mode

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    ALERT_STATUSES = {Status.ENTRY_PENDING, Status.PROTECTED, Status.CLOSED, Status.NEEDS_REVIEW,
                      Status.REPLACED, Status.SKIPPED, Status.NO_FILL, Status.EXITING}

    def _finish(self, trade: Trade, status: str, note: str | None = None, level=logging.INFO) -> None:
        trade.status = status
        if note:
            trade.note = note
        self.store.save(trade)
        logger.log(level, "%s [%s] %s %s -> %s%s", self.index_tag(trade.underlying), trade.id, trade.signal_key,
                   trade.tradingsymbol or "", status, f" | {note}" if note else "")
        self._event(f"STATUS_{status}", trade, note=note)
        if status in self.ALERT_STATUSES:
            self._alert(trade, status, note)

    def _event(self, event: str, trade: Trade | None = None, **details) -> None:
        if self.events is None:
            return
        self.events.log(event, trade_id=trade.id if trade else None,
                        signal_id=trade.signal_id if trade else None,
                        **{k: v for k, v in details.items() if v is not None})

    # ------------------------------------------------------------------ alerts / P&L
    INDEX_TAGS = {"NIFTY": "\U0001f537 NIFTY", "SENSEX": "\U0001f536 SENSEX"}

    @classmethod
    def index_tag(cls, underlying: str | None) -> str:
        u = (underlying or "").upper()
        return cls.INDEX_TAGS.get(u, f"\u25ab\ufe0f {u}" if u else "")

    WIN_LABELS = {"TARGET", "IMMEDIATE_TARGET"}
    LOSS_LABELS = {"STOPLOSS", "IMMEDIATE_SL"}

    @staticmethod
    def _money(value: float | None) -> str:
        if value is None:
            return "n/a"
        sign = "+" if value > 0 else "-" if value < 0 else ""
        return f"{sign}\u20b9{abs(value):,.2f}"

    def day_pnl(self) -> dict:
        """Realised P&L of today's closed trades in the current mode."""
        today = now_ist().date().isoformat()
        closed = [t for t in self.store.trades.values()
                  if self._mine(t) and t.status == Status.CLOSED and (t.exited_at or t.created_at)[:10] == today]
        calls: dict[str, float] = {}
        for t in closed:
            if t.pnl is not None:
                key = t.group_id or t.id
                calls[key] = calls.get(key, 0.0) + t.pnl
        pnls = list(calls.values())
        by_index: dict[str, float] = {}
        for t in closed:
            if t.pnl is not None:
                by_index[t.underlying] = round(by_index.get(t.underlying, 0.0) + t.pnl, 2)
        return {"total": round(sum(pnls), 2), "trades": len(calls), "by_index": by_index,
                "wins": sum(1 for p in pnls if p > 0), "losses": sum(1 for p in pnls if p <= 0)}

    def _day_line(self) -> str:
        d = self.day_pnl()
        icon = "\U0001f7e2" if d["total"] > 0 else "\U0001f534" if d["total"] < 0 else "\u26aa"
        split = " | ".join(f"{self.index_tag(u)} {self._money(v)}" for u, v in sorted(d["by_index"].items()))
        return (f"\U0001f4ca Today's P&L: {icon} {self._money(d['total'])}  "
                f"({d['trades']} closed: {d['wins']}W / {d['losses']}L)" + (f"\n     {split}" if split else ""))

    def _closed_text(self, trade: Trade) -> str:
        label = trade.exit_reason or ""
        if label in self.WIN_LABELS:
            head = "\U0001f7e2\U0001f7e2\U0001f7e2 TARGET HIT \u2705"
        elif label in self.LOSS_LABELS:
            head = "\U0001f534\U0001f534\U0001f534 STOPLOSS HIT \u274c"
        elif label == "EXIT_MESSAGE":
            head = "\U0001f6aa EXITED ON CHANNEL MESSAGE"
        else:
            head = "\u26aa TRADE CLOSED"
        pts = f"{trade.pnl_points:+.2f} pts x {trade.filled_quantity}" if trade.pnl_points is not None else ""
        return "\n".join([
            self.index_tag(trade.underlying),
            f"{head}  [{self.s.trade_mode.upper()}]",
            f"{trade.tradingsymbol}",
            f"Entry {trade.avg_fill_price} \u2192 Exit {trade.exit_price}  ({pts})",
            f"Trade P&L: {self._money(trade.pnl)}",
            self._day_line(),
        ])

    def _send(self, text: str, trade: Trade | None = None) -> None:
        if trade is not None:
            tag = self.index_tag(trade.underlying)
            if tag and not text.startswith(tag):
                text = f"{tag}\n{text}"
        if not (self.notifier and self.s.alerts_enabled):
            return

        async def send():
            await self.notifier(text)
            self._event("ALERT_SENT", trade, text=text)
        try:
            task = asyncio.get_running_loop().create_task(send())
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _slice_label(trade: Trade) -> str:
        return f" (slice {trade.slice_no}/{trade.slice_count})" if (trade.slice_count or 1) > 1 else ""

    def _group(self, trade: Trade) -> list[Trade]:
        if not trade.group_id:
            return [trade]
        return sorted((t for t in self.store.trades.values() if t.group_id == trade.group_id),
                      key=lambda t: t.slice_no or 0)

    def _group_closed(self, trade: Trade) -> None:
        """All slices of a split call are finished: one combined result alert."""
        members = self._group(trade)
        if any(t.status in Status.ACTIVE for t in members):
            return
        closed = [t for t in members if t.status == Status.CLOSED and t.filled_quantity]
        if not closed:
            return
        qty = sum(t.filled_quantity for t in closed)
        entry = round(sum(t.avg_fill_price * t.filled_quantity for t in closed) / qty, 2)
        priced = [t for t in closed if t.exit_price is not None]
        exit_px = round(sum(t.exit_price * t.filled_quantity for t in priced) / sum(t.filled_quantity for t in priced), 2) \
            if priced else None
        pnl = round(sum(t.pnl or 0 for t in closed), 2)
        labels = {t.exit_reason for t in closed}
        if labels <= self.WIN_LABELS:
            head = "\U0001f7e2\U0001f7e2\U0001f7e2 TARGET HIT \u2705"
        elif labels <= self.LOSS_LABELS:
            head = "\U0001f534\U0001f534\U0001f534 STOPLOSS HIT \u274c"
        elif labels == {"EXIT_MESSAGE"}:
            head = "\U0001f6aa EXITED ON CHANNEL MESSAGE"
        else:
            head = "\u26aa TRADE CLOSED (mixed exits)"
        lines = [self.index_tag(trade.underlying), f"{head}  [{self.s.trade_mode.upper()}]",
                 f"{trade.tradingsymbol}  ({len(closed)} orders, {qty} qty)",
                 f"Avg entry {entry} \u2192 Avg exit {exit_px}",
                 f"Trade P&L: {self._money(pnl)}"]
        review = [t for t in members if t.status == Status.NEEDS_REVIEW]
        if review:
            lines.append(f"\U0001f6a8 {len(review)} order(s) need review - check Kite")
        lines.append(self._day_line())
        text = "\n".join(lines)
        logger.info("%s", text.replace("\n", " | "))
        self._send(text, trade)

    def _alert(self, trade: Trade, status: str, note: str | None) -> None:
        split = (trade.slice_count or 1) > 1
        if split and status == Status.ENTRY_PENDING:
            return  # one combined alert is sent after all slices are placed
        if split and status == Status.REPLACED and trade.slice_no != 1:
            return
        if status == Status.SKIPPED and (note or "").startswith(DISCARDED):
            if split:
                self._group_closed(trade)
            return  # the avoid/mistake message gets one combined alert
        if split and status == Status.CLOSED:
            self._group_closed(trade)
            return
        if split and status in (Status.NO_FILL, Status.NEEDS_REVIEW, Status.SKIPPED):
            self._group_closed(trade)   # may be the last slice to finish
        if status == Status.CLOSED:
            text = self._closed_text(trade)
            logger.info("%s", text.replace("\n", " | "))
            self._send(text, trade)
            return
        icon = {"NEEDS_REVIEW": "\U0001f6a8 ACTION NEEDED", "PROTECTED": "\U0001f6e1", "ENTRY_PENDING": "\u23f3",
                "EXITING": "\u21a9\ufe0f", "SKIPPED": "\u23ed", "NO_FILL": "\u2716\ufe0f",
                "REPLACED": "\u270f\ufe0f ORDER UPDATED"}.get(status, "")
        parts = [f"{icon} [{self.s.trade_mode.upper()}] {trade.tradingsymbol or trade.signal_key}: {status}"
                 f"{self._slice_label(trade)}"]
        if status == Status.ENTRY_PENDING:
            parts.append(f"BUY {trade.quantity} {trade.entry_order_type} trigger {trade.order_trigger or trade.entry_trigger} "
                         f"limit {trade.entry_limit} | SL {trade.stoploss}"
                         + (f" | target {trade.signal_target}" if trade.signal_target else ""))
        if status == Status.PROTECTED:
            parts.append(f"filled {trade.filled_quantity} @ {trade.avg_fill_price} | SL {trade.sl_trigger} | "
                         f"target {trade.target_price}")
        if note:
            parts.append(note)
        self._send("\n".join(parts), trade)

    @staticmethod
    def _call_text(signal) -> str:
        tgt = f" | target {signal.target:g}" if signal.target else ""
        return (f"{signal.underlying} {signal.strike} {signal.option_type} | entry {signal.entry_trigger:g} | "
                f"SL {signal.stoploss:g}{tgt}")

    def _instrument(self, trade: Trade) -> Instrument:
        return Instrument(
            tradingsymbol=trade.tradingsymbol, exchange=trade.exchange, lot_size=trade.lot_size or 1,
            tick_size=trade.tick_size or 0.05, expiry=now_ist().date(),
        )

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._resume()
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def stop(self) -> None:
        """Cancel entries that are still waiting so nothing fills while the bot is off."""
        self._stopping = True
        for task in list(self._tasks):
            task.cancel()
        if self._monitor_task:
            self._monitor_task.cancel()
        pending = [t for t in self.store.active() if self._mine(t) and t.status == Status.ENTRY_PENDING]
        if not pending:
            return
        logger.warning("Shutting down: cancelling %d pending entry order(s)", len(pending))
        for trade in pending:
            try:
                await asyncio.to_thread(self.broker.cancel_order, trade.entry_order_id)
            except Exception:
                logger.warning("[%s] cancel on shutdown failed", trade.id, exc_info=True)
        await asyncio.sleep(2)
        # Anything that filled before the cancel still gets its GTT.
        try:
            await self._check_entries(force_final=True)
        except Exception:
            logger.exception("Final fill check failed - CHECK KITE POSITIONS MANUALLY")

    def _resume(self) -> None:
        for trade in self.store.active():
            if not self._mine(trade):
                continue
            if trade.status == Status.PROTECTING:
                self._finish(trade, Status.NEEDS_REVIEW,
                             "bot stopped while placing the exit GTT - check Kite GTTs/positions", logging.CRITICAL)
            elif isinstance(self.broker, PaperBroker) and trade.status in (Status.ENTRY_PENDING, Status.PROTECTED,
                                                                          Status.EXITING):
                self._finish(trade, Status.NO_FILL if trade.status == Status.ENTRY_PENDING else Status.CLOSED,
                             "paper trade ended by restart")
            elif trade.status == Status.QUEUED:
                if self.s.outside_hours_action == "queue" and trade.created_at[:10] == now_ist().date().isoformat():
                    self._spawn(self._wait_and_enter(trade))
                else:
                    self._finish(trade, Status.SKIPPED, "queued signal from an earlier session")
            else:
                logger.info("[%s] Resuming %s (%s)", trade.id, trade.signal_key, trade.status)

    # ------------------------------------------------------------------ signals
    async def handle_message(self, text: str, message_id=None, reply_to=None) -> Trade | None:
        message_ref = None if message_id is None else str(message_id)
        if message_ref is not None:
            if message_ref in self._seen_messages:
                return None
            self._seen_messages.add(message_ref)

        # Record the message BEFORE doing anything with it. The database refuses the same
        # Telegram message twice, so a replay after a restart can never create a second trade.
        signal_id = None
        if self.signals is not None:
            signal_id = self.signals.record_received(text, message_ref)
            if signal_id is None:
                logger.warning("Telegram message %s was already processed earlier; ignored", message_ref)
                return None

        command = parse_command(text)
        if command == "STOP" or (command == "RESUME" and self.s.resume_in_channel):
            await self.handle_command(text, "the channel")
            self._decide(signal_id, command)
            return None

        chat = message_ref.rsplit(":", 1)[0] if message_ref and ":" in message_ref else None
        signal = parse_signal(text)
        if self.s.mistake_on_message and parse_mistake(text):
            async with self._signal_lock:
                await self._handle_mistake(text, signal_id, chat, reply_to, with_call=signal is not None)
            if signal is None:
                return None
        elif self.s.avoid_on_message and (avoid := parse_avoid(text)) is not None:
            async with self._signal_lock:
                await self._handle_avoid(avoid, text, signal, signal_id, chat, reply_to)
            exit_too = parse_exit(text)
            if exit_too is None or "exit" not in text.lower():
                return None

        exit_call = parse_exit(text) if self.s.exit_on_message else None
        if exit_call is not None:
            async with self._signal_lock:
                await self._handle_exit_message(exit_call, text, signal_id, message_ref, reply_to)
            return None

        if signal is None:
            logger.info("Ignored message (not a signal): %r", (text or "")[:120])
            self._decide(signal_id, "NOT_A_SIGNAL")
            if self.s.exit_on_message and mentions_exit(text):
                self._mention_alert(text)
            return None
        if self.signals is not None:
            self.signals.record_parsed(signal_id, signal)
        logger.info("%s Signal: %s entry>%s SL %s target %s", self.index_tag(signal.underlying), signal.key, signal.entry_trigger, signal.stoploss,
                    signal.target if signal.target else f"fill+{self.s.for_underlying(signal.underlying).target_points:g}")

        async with self._signal_lock:  # one signal at a time through the checks
            context = None
            fix, wrong = self._take_correction(signal, chat)
            if wrong:                                   # same option, already bought: correct it, don't buy again
                for i, t in enumerate(wrong):
                    t.entry_trigger = signal.entry_trigger
                    await self._update_trade(t, signal, signal_id, announce=(i == 0))
                return None
            if not self.s.allow_duplicate_signals:
                running = self.store.active_for_key(signal.key, self.s.trade_mode)
                same = [t for t in running if abs(t.entry_trigger - signal.entry_trigger) < 1e-6]
                if same:
                    existing = same[0]
                    sl_changed = abs(existing.stoploss - signal.stoploss) > 1e-6
                    tgt_changed = signal.target is not None and signal.target != existing.signal_target
                    if sl_changed or tgt_changed:
                        for i, t in enumerate(sorted(same, key=lambda t: t.slice_no or 0)):
                            await self._update_trade(t, signal, signal_id, announce=(i == 0))
                        return None
                    current = (f"entry {existing.entry_trigger:g} | SL {existing.stoploss:g}"
                               + (f" | target {existing.signal_target:g}" if existing.signal_target else ""))
                    text = (f"{self.index_tag(signal.underlying)}\n"
                            f"\U0001f501 DUPLICATE CALL IGNORED  [{self.s.trade_mode.upper()}]\n"
                            f"Call: {self._call_text(signal)}\n"
                            f"Already running: {existing.tradingsymbol or existing.signal_key} ({existing.status}) "
                            f"{current}  [trade {existing.id}]")
                    logger.warning("%s", text.replace("\n", " | "))
                    self._send(text, existing)
                    self._event("DUPLICATE_IGNORED", existing, raw_text=text)
                    self._decide(signal_id, "DUPLICATE_IGNORED",
                                 f"same call as trade {existing.id} ({existing.status})", existing.id)
                    return None
                for old in [t for t in running if t.status in (Status.QUEUED, Status.ENTRY_PENDING)]:
                    if not await self._replace_pending(old, signal.entry_trigger, signal):
                        logger.error("Could not confirm that pending entry %s (%s @ %s) was cancelled; "
                                     "new signal @ %s NOT placed to avoid a double position",
                                     old.entry_order_id, old.signal_key, old.entry_trigger, signal.entry_trigger)
                        self._decide(signal_id, "REPLACE_FAILED",
                                     f"could not confirm cancel of pending entry {old.entry_order_id}", old.id)
                        return None
                    context = f"replaced pending entry {old.entry_trigger} (trade {old.id})"
                if [t for t in running if t.status in Status.IN_POSITION]:
                    logger.info("Signal %s @ %s has a new entry price while an earlier trade is open; "
                                "taking it as a separate trade", signal.key, signal.entry_trigger)
                    context = "second trade on this strike (earlier trade still open)"
            if fix:
                context = f"replaces {fix['name']} (typing mistake)"

            blocked = self._no_new_calls()
            if blocked:
                code, why = blocked
                logger.warning("%s call ignored: %s | %s", STOP_LOG, self._call_text(signal), why)
                self._decide(signal_id, code, why)
                self._send(f"{self.index_tag(signal.underlying)}\n\u23f9 CALL IGNORED  [{self.s.trade_mode.upper()}]\n"
                           f"{self._call_text(signal)}\nBecause {why}.")
                return None

            trade = Trade(
                id=uuid.uuid4().hex[:12], signal_key=signal.key, underlying=signal.underlying,
                strike=signal.strike, option_type=signal.option_type, entry_trigger=signal.entry_trigger,
                stoploss=signal.stoploss, signal_target=signal.target, mode=self.s.trade_mode,
                telegram_message_id=message_ref, signal_id=signal_id,
            )
            self.store.save(trade)
            self._event("TRADE_CREATED", trade, context=context, raw_text=text)

            now = now_ist()
            if now.weekday() >= 5:
                self._finish(trade, Status.SKIPPED, "weekend")
            elif now.time() >= self.s.entry_cancel_time:
                self._finish(trade, Status.SKIPPED, f"after entry cutoff {self.s.entry_cancel_time:%H:%M}")
            elif now.time() < self.s.market_open:
                if self.s.outside_hours_action == "queue":
                    logger.info("[%s] Market not open; queued until %s", trade.id, self.s.market_open)
                    self._spawn(self._wait_and_enter(trade))
                else:
                    self._finish(trade, Status.SKIPPED, "before market open")
            else:
                await self._enter(trade)
            self._decide_for_trade(trade, context)
            return trade

    def _decide(self, signal_id, decision: str, reason: str | None = None, trade_id: str | None = None) -> None:
        if self.signals is None:
            return
        try:
            self.signals.record_decision(signal_id, decision, reason, trade_id)
        except Exception:
            logger.warning("Could not record signal decision", exc_info=True)

    def _decide_for_trade(self, trade: Trade, context: str | None = None) -> None:
        if trade.status == Status.SKIPPED:
            self._decide(trade.signal_id, "SKIPPED", trade.note, trade.id)
        elif trade.status == Status.QUEUED:
            self._decide(trade.signal_id, "QUEUED", "waiting for market open", trade.id)
        elif trade.status == Status.NO_FILL:
            self._decide(trade.signal_id, "ORDER_FAILED", trade.note, trade.id)
        else:
            how = "market entry" if trade.market_entry else "entry at trigger"
            self._decide(trade.signal_id, "TRADED", f"{how}" + (f"; {context}" if context else ""), trade.id)

    async def _wait_and_enter(self, trade: Trade) -> None:
        open_at = dt.datetime.combine(now_ist().date(), self.s.market_open, tzinfo=now_ist().tzinfo)
        delay = (open_at - now_ist()).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay + 1)
        async with self._signal_lock:
            if trade.status == Status.QUEUED:  # may have been replaced while waiting
                await self._enter(trade)
                self._decide_for_trade(trade)

    @staticmethod
    def _change_note(old: Trade, signal, new_entry: float | None = None) -> str:
        changes = []
        if new_entry is not None and abs(new_entry - old.entry_trigger) > 1e-6:
            changes.append(f"entry {old.entry_trigger:g} \u2192 {new_entry:g}")
        if signal is not None and abs(signal.stoploss - old.stoploss) > 1e-6:
            changes.append(f"SL {old.stoploss:g} \u2192 {signal.stoploss:g}")
        if signal is not None and signal.target is not None and signal.target != old.signal_target:
            before = f"{old.signal_target:g}" if old.signal_target else "fill+N"
            changes.append(f"target {before} \u2192 {signal.target:g}")
        return "Updated: " + (", ".join(changes) if changes else "no change")

    async def _update_trade(self, trade: Trade, signal, signal_id, announce: bool = True) -> None:
        """Same entry, new SL and/or target: update the existing trade instead of opening another."""
        note = self._change_note(trade, signal)
        mode = self.s.trade_mode.upper()
        if trade.status in (Status.QUEUED, Status.ENTRY_PENDING):
            trade.stoploss = signal.stoploss
            if signal.target is not None:
                trade.signal_target = signal.target
            self.store.save(trade)
            applied = "applied - used when the entry fills"
        elif trade.status == Status.PROTECTED:
            ok, applied = await self._modify_gtt(trade, signal)
            if not ok:
                text = (f"{self.index_tag(trade.underlying)}\n"
                        f"\u26a0\ufe0f UPDATE NOT APPLIED  [{mode}] {trade.tradingsymbol}\n{note}\n{applied}")
                logger.warning("%s", text.replace("\n", " | "))
                self._send(text, trade)
                self._decide(signal_id, "UPDATE_FAILED", applied, trade.id)
                return
        else:
            text = (f"{self.index_tag(trade.underlying)}\n"
                    f"\u26a0\ufe0f UPDATE IGNORED  [{mode}] {trade.tradingsymbol}\n{note}\n"
                    f"Trade is {trade.status} (exit in progress)")
            logger.warning("%s", text.replace("\n", " | "))
            self._send(text, trade)
            self._decide(signal_id, "UPDATE_IGNORED", f"trade {trade.status}", trade.id)
            return
        if not announce:
            self._event("TRADE_UPDATED", trade, change=note, applied=applied)
            return
        if (trade.slice_count or 1) > 1:
            applied += f" (all {trade.slice_count} orders of this call)"
        text = (f"{self.index_tag(trade.underlying)}\n"
                f"\u270f\ufe0f ORDER UPDATED  [{mode}] {trade.tradingsymbol or trade.signal_key} ({trade.status})\n"
                f"Call: {self._call_text(signal)}\n{note}\n{applied}")
        logger.info("%s", text.replace("\n", " | "))
        self._event("TRADE_UPDATED", trade, change=note, applied=applied)
        self._send(text, trade)
        self._decide(signal_id, "UPDATED", note, trade.id)

    async def _modify_gtt(self, trade: Trade, signal) -> tuple[bool, str]:
        """Move the live OCO GTT to the new SL/target. Returns (ok, message)."""
        inst = self._instrument(trade)
        new_sl = signal.stoploss
        p = self.s.for_underlying(trade.underlying)
        sl_trigger = inst.round_down(new_sl - p.sl_trigger_offset)
        sl_limit = max(inst.tick_size, inst.round_down(sl_trigger - p.sl_limit_buffer))
        if signal.target is not None and not trade.market_entry:
            target = inst.round_up(signal.target)
        else:
            target = trade.target_price
        try:
            ltp = trade.avg_fill_price if self._offline_paper else await asyncio.to_thread(self.broker.ltp, inst)
        except Exception as exc:
            return False, f"could not read LTP: {exc}"
        if not (sl_trigger < ltp < target):
            return False, f"LTP {ltp} is already beyond the new SL {sl_trigger} / target {target}; GTT left unchanged"
        try:
            await asyncio.to_thread(self.broker.modify_oco_gtt, trade.gtt_id, inst, trade.filled_quantity,
                                    self.s.order_product, ltp, sl_trigger, sl_limit, target, target)
        except Exception as exc:
            return False, f"GTT modify failed: {exc} - old SL/target still active"
        trade.stoploss = new_sl
        if signal.target is not None:
            trade.signal_target = signal.target
        trade.sl_trigger, trade.target_price = sl_trigger, target
        self.store.save(trade)
        self._event("GTT_MODIFIED", trade, gtt_id=trade.gtt_id, sl_trigger=sl_trigger, sl_limit=sl_limit,
                    target=target, ltp=ltp)
        return True, f"GTT {trade.gtt_id} now: SL {sl_trigger} (limit {sl_limit}) / target {target}"

    async def _replace_pending(self, old: Trade, new_price: float, signal=None) -> bool:
        """Cancel a not-yet-filled entry because a new price came for the same strike."""
        return await self._cancel_pending(old, Status.REPLACED, self._change_note(old, signal, new_price))

    async def _cancel_pending(self, old: Trade, status: str, note: str) -> bool:
        self._busy.add(old.id)     # so the monitor can't handle the same fill a second time
        try:
            return await self._cancel_pending_now(old, status, note)
        finally:
            self._busy.discard(old.id)

    async def _cancel_pending_now(self, old: Trade, final: str, note: str) -> bool:
        """Cancel an entry that isn't bought yet and end the trade as `final`.

        Returns True when the state is certain: it is cancelled with nothing filled, or it filled in
        the meantime (then it gets its own SL/target GTT and stays open). False = state unknown.
        """
        if old.status == Status.QUEUED:
            self._finish(old, final, note)
            return True
        if old.status != Status.ENTRY_PENDING:
            return True               # it was bought or ended while we got here

        logger.info("[%s] Cancelling pending entry %s for %s @ %s: %s", old.id, old.entry_order_id,
                    old.signal_key, old.entry_trigger, note)
        try:
            await asyncio.to_thread(self.broker.cancel_order, old.entry_order_id)
        except Exception:
            logger.warning("[%s] cancel request failed; checking order state", old.id, exc_info=True)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPLACE_CANCEL_WAIT_SECONDS
        while True:
            try:
                orders = {str(o["order_id"]): o for o in await asyncio.to_thread(self.broker.orders)}
                order = orders.get(str(old.entry_order_id))
            except Exception:
                order = None
            if order is not None:
                status = str(order.get("status", "")).upper()
                filled = int(order.get("filled_quantity") or 0)
                if status in TERMINAL:
                    self._cancelled_entry = True
                    if filled > 0:
                        logger.info("[%s] Old entry filled %s before the cancel; protecting it", old.id, filled)
                        await self._protect(old, filled, float(order.get("average_price") or 0))
                    else:
                        self._finish(old, final, note)
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(1)

    async def _untracked_kite_exposure(self, inst: Instrument) -> str | None:
        """Live only: refuse to enter if Kite already has an open BUY order or a position in this
        option that this bot is not tracking (manual trade, old bot, second PC, deleted state file)."""
        if isinstance(self.broker, PaperBroker):
            return None
        mine = [t for t in self.store.trades.values() if t.mode == self.s.trade_mode]
        known_ids = {str(i) for t in mine for i in (t.entry_order_id, t.exit_order_id) if i}
        orders = await asyncio.to_thread(self.broker.orders)
        for o in orders:
            if (o.get("tradingsymbol") == inst.tradingsymbol and str(o.get("transaction_type")).upper() == "BUY"
                    and str(o.get("status", "")).upper() not in TERMINAL and str(o.get("order_id")) not in known_ids):
                return f"Kite already has an open BUY order {o.get('order_id')} for {inst.tradingsymbol} not placed by this bot"
        net = sum(int(p.get("quantity") or 0) for p in await asyncio.to_thread(self.broker.positions)
                  if p.get("tradingsymbol") == inst.tradingsymbol and p.get("exchange") == inst.exchange)
        tracked = sum(t.filled_quantity for t in mine
                      if t.tradingsymbol == inst.tradingsymbol and t.status in Status.IN_POSITION)
        if net > tracked:
            return f"Kite shows {net} qty of {inst.tradingsymbol} but this bot only tracks {tracked}"
        return None

    async def _enter(self, trade: Trade) -> None:
        # 1. Instrument
        try:
            if self._offline_paper:
                inst = Instrument(
                    tradingsymbol=trade.signal_key, exchange=EXCHANGE_FOR[trade.underlying], lot_size=1,
                    tick_size=EXCHANGE_FOR_DEFAULT_TICK, expiry=now_ist().date(),
                )
            else:
                inst = await asyncio.to_thread(self.resolver.resolve, trade.underlying, trade.strike, trade.option_type)
        except Exception as exc:
            self._finish(trade, Status.SKIPPED, f"instrument lookup failed: {exc}", logging.ERROR)
            return

        p = self.s.for_underlying(trade.underlying)
        quantity = p.lots_per_trade * inst.lot_size
        trade.tradingsymbol, trade.exchange = inst.tradingsymbol, inst.exchange
        trade.lot_size, trade.tick_size, trade.quantity = inst.lot_size, inst.tick_size, quantity
        trade.expiry = inst.expiry.isoformat() if inst.expiry else None
        if p.max_qty_per_order and quantity > p.max_qty_per_order:
            self._finish(trade, Status.SKIPPED,
                         f"quantity {quantity} is above MAX_QTY_PER_ORDER {p.max_qty_per_order}", logging.ERROR)
            return

        try:
            problem = await self._untracked_kite_exposure(inst)
        except Exception as exc:
            problem = f"could not check existing Kite orders/positions: {exc}"
        if problem:
            self._finish(trade, Status.SKIPPED, problem, logging.ERROR)
            return

        # 2. Is the price already above the trigger?
        trigger = trade.order_trigger = inst.round_nearest(trade.entry_trigger + p.entry_trigger_offset)
        ltp = None
        if not self._offline_paper:
            try:
                ltp = await asyncio.to_thread(self.broker.ltp, inst)
            except Exception as exc:
                self._finish(trade, Status.SKIPPED, f"could not read LTP: {exc}", logging.ERROR)
                return
        trade.ltp_at_signal = ltp

        if ltp is not None and ltp >= trigger:
            above = round(ltp - trade.entry_trigger, 2)      # measured from the price in the call
            too_far = p.max_chase_points > 0 and above > p.max_chase_points
            if self.s.above_trigger_action == "market" and not too_far:
                # "Market" entry as a marketable LIMIT (LTP + buffer): fills at the best available
                # price like a market order, but can never fill far above the LTP in a thin option.
                order_type, trigger_price = "LIMIT", None
                limit = inst.round_up(ltp + p.market_entry_buffer)
                trade.market_entry = True
                logger.info("[%s] LTP %s already above entry %s -> buying at market (LIMIT %s); "
                            "SL stays %s, target = fill + %g", trade.id, ltp, trigger, limit, trade.stoploss,
                            p.target_points)
            else:
                reason = (f"{above:g} points above, more than MAX_CHASE_POINTS {p.max_chase_points:g}"
                          if too_far else "ABOVE_TRIGGER_ACTION=skip")
                self._finish(trade, Status.SKIPPED, f"LTP {ltp} already above entry {trade.entry_trigger:g} ({reason})")
                return
        else:
            order_type, trigger_price = "SL", trigger
            limit = inst.round_up(trigger + p.entry_limit_buffer)

        # 3. Size the order to the free funds, then place it
        total_lots, funds = p.lots_per_trade, None
        if not self._offline_paper:
            total_lots, funds = await self._affordable_lots(trade.underlying, inst.lot_size, limit)
        if total_lots < p.min_lots_per_trade:
            self._finish(trade, Status.SKIPPED,
                         f"not enough funds: \u20b9{max(0, funds or 0):,.0f} free covers {total_lots} lot(s), "
                         f"minimum is {p.min_lots_per_trade} (1 lot = \u20b9{inst.lot_size * limit:,.0f})", logging.ERROR)
            return
        quantity = trade.quantity = total_lots * inst.lot_size
        trade.requested_lots = p.lots_per_trade if total_lots < p.lots_per_trade else None

        # 4. Place the entry - split into several orders if above the exchange freeze limit
        lots = [total_lots]
        if p.max_lots_per_order and total_lots > p.max_lots_per_order:
            full, rest = divmod(total_lots, p.max_lots_per_order)
            lots = [p.max_lots_per_order] * full + ([rest] if rest else [])
        if len(lots) == 1:
            await self._place_entry(trade, inst, quantity, total_lots, order_type, limit, trigger_price, ltp)
            return

        slices = [trade]
        trade.group_id, trade.slice_no, trade.slice_count = trade.id, 1, len(lots)
        for i in range(2, len(lots) + 1):
            child = dataclasses.replace(trade, id=uuid.uuid4().hex[:12], slice_no=i, entry_order_id=None)
            slices.append(child)
        logger.info("[%s] %d lots is above the freeze limit of %d: splitting into %d orders (%s lots)",
                    trade.id, total_lots, p.max_lots_per_order, len(lots), " + ".join(map(str, lots)))
        for t, n in zip(slices, lots):
            t.quantity = n * inst.lot_size
            self.store.save(t)
            await self._place_entry(t, inst, t.quantity, n, order_type, limit, trigger_price, ltp)
        placed = [t for t in slices if t.status == Status.ENTRY_PENDING]
        if placed:
            how = "market (LIMIT " + f"{limit})" if order_type == "LIMIT" else f"SL trigger {trigger_price} limit {limit}"
            self._send(
                f"\u23f3 [{self.s.trade_mode.upper()}] {trade.tradingsymbol}: ENTRY_PENDING\n"
                f"BUY {sum(t.quantity for t in placed)} qty = {sum(lots[t.slice_no - 1] for t in placed)} lots "
                f"in {len(placed)} orders ({' + '.join(str(lots[t.slice_no - 1]) for t in placed)} lots)\n"
                f"{how} | SL {trade.stoploss}" + (f" | target {trade.signal_target}" if trade.signal_target else "")
                + (f"\n{self._reduced_note(trade, total_lots)}" if trade.requested_lots else ""),
                trade)

    # ------------------------------------------------------------------ funds
    async def _free_funds(self) -> float | None:
        """Rupees free for a new option buy; None = unknown/unlimited (Kite then has the last word)."""
        try:
            funds = await asyncio.to_thread(self.broker.available_funds)
        except Exception as exc:
            logger.warning("Could not read available funds (%s)", exc)
            return None
        return None if funds is None else funds - self.s.funds_reserve

    def _lots_that_fit(self, underlying: str, lot_size: int, limit: float, funds: float | None) -> int:
        """Lots (up to LOTS_PER_TRADE) that `funds` can pay for at the limit price, charges included."""
        p = self.s.for_underlying(underlying)
        if funds is None:
            return p.lots_per_trade
        for lots in range(p.lots_per_trade, 0, -1):
            orders = -(-lots // p.max_lots_per_order) if p.max_lots_per_order else 1
            # brokerage + GST per order, and a small allowance for exchange charges and stamp duty
            if lots * lot_size * limit * 1.001 + 25 * orders <= funds:
                return lots
        return 0

    async def _affordable_lots(self, underlying: str, lot_size: int, limit: float) -> tuple[int, float | None]:
        """(lots, free funds). Right after a cancelled order Kite can still show its money as used,
        so a short result is checked again for a few seconds before buying fewer lots."""
        want = self.s.for_underlying(underlying).lots_per_trade
        just_cancelled, self._cancelled_entry = self._cancelled_entry, False
        for attempt in range(FUNDS_REFRESH_TRIES if just_cancelled else 1):
            if attempt:
                await asyncio.sleep(1)
            funds = await self._free_funds()
            lots = self._lots_that_fit(underlying, lot_size, limit, funds)
            if lots >= want:
                break
        return lots, funds

    @staticmethod
    def _reduced_note(trade: Trade, lots: int) -> str | None:
        if not trade.requested_lots:
            return None
        if (trade.slice_count or 1) > 1:
            return f"\u26a0\ufe0f Reduced from {trade.requested_lots} lots: not enough funds"
        return f"\u26a0\ufe0f Funds cover {lots} of {trade.requested_lots} lots"

    async def _place_entry(self, trade: Trade, inst: Instrument, quantity: int, lots: int, order_type: str,
                           limit: float, trigger_price: float | None, ltp: float | None) -> None:
        trade.entry_order_type, trade.entry_limit = order_type, limit
        trade.entry_placed_at = now_ist().isoformat(timespec="seconds")
        logger.info("[%s] Entry: BUY %s %s qty=%s (%d lot x %d)%s trigger=%s limit=%s product=%s LTP=%s",
                    trade.id, order_type, inst.key, quantity, lots, inst.lot_size, self._slice_label(trade),
                    trigger_price, limit, self.s.order_product, ltp)
        try:
            order_id = await asyncio.to_thread(
                self.broker.place_entry, inst, quantity, self.s.order_product, order_type, limit,
                trigger_price, trade.id,
            )
        except Exception as exc:
            # A timeout can still mean Kite accepted the order: look for it by our tag.
            order_id = await self._find_order_by_tag(trade.id)
            if order_id is None:
                self._finish(trade, Status.NO_FILL, f"entry order rejected/failed: {exc}", logging.ERROR)
                return
            logger.warning("[%s] place_order raised (%s) but order %s exists; tracking it", trade.id, exc, order_id)

        trade.entry_order_id = order_id
        self._event("ORDER_PLACED", trade, order_id=order_id, side="BUY", order_type=order_type,
                    trigger_price=trigger_price, price=limit, quantity=quantity, product=self.s.order_product,
                    tradingsymbol=inst.tradingsymbol, exchange=inst.exchange, ltp=ltp)
        self._finish(trade, Status.ENTRY_PENDING, self._reduced_note(trade, lots))
        logger.info("[%s] Entry order id %s", trade.id, order_id)

    # ------------------------------------------------------------------ STOP / RESUME
    def stopped_by_user(self) -> bool:
        last = self.switch.last() if self.switch else None
        return bool(last) and last["command"] == "STOP"

    def _no_new_calls(self) -> tuple[str, str] | None:
        """(decision code, reason) while new calls must not be traded."""
        if self.stopped_by_user():
            return "STOPPED", "you stopped trading; send RESUME to start again"
        return None

    async def handle_command(self, text: str, source: str = "Saved Messages") -> bool:
        """STOP or RESUME, from your own Saved Messages or the signal channel. Returns True if it was a command."""
        command = parse_command(text)
        if command is None or self.switch is None:
            return False
        logger.warning("%s %s received from %s", STOP_LOG, command, source)
        if command == "STOP":
            await self._stop_trading(source)
        else:
            await self._resume_trading(source)
        return True

    async def _stop_trading(self, source: str) -> None:
        again = self.stopped_by_user()
        if not again:
            self.switch.record("STOP", source)       # at once: a call arriving right now is already refused
            self._event("STOPPED_BY_USER", source=source)
        async with self._signal_lock:                # an order being placed this moment is finished, then cancelled
            gone, bought, unknown = await self._discard(self._posted_calls(None), "you stopped trading")
        lines = [f"\u23f9 TRADING {'ALREADY ' if again else ''}STOPPED  [{self.s.trade_mode.upper()}]"]
        self._stop_details(lines, gone, bought, unknown)
        lines.append(f"New calls are ignored, also tomorrow. {HOW_TO_RESUME}")
        logger.warning("%s %s", STOP_LOG, " | ".join(lines))
        self._send("\n".join(lines))

    @staticmethod
    def _stop_details(lines: list[str], gone, bought, unknown) -> None:
        if gone:
            lines.append("Waiting orders cancelled: " + ", ".join(gone))
        if bought:
            lines.append("NOT sold, still open with SL and target: " + ", ".join(bought))
        if unknown:
            lines.append("\U0001f6a8 ACTION NEEDED: could not confirm the cancel of " + ", ".join(unknown) + ". Check Kite.")

    async def _resume_trading(self, source: str) -> None:
        async with self._signal_lock:
            if self.stopped_by_user():
                self.switch.record("RESUME", source)
                self._event("RESUMED_BY_USER", source=source)
                reply = "Taking new calls again. Calls posted while it was stopped are not taken."
                if now_ist().time() >= self.s.entry_cancel_time:
                    reply += f"\nNote: no new entries after {self.s.entry_cancel_time:%H:%M} today."
            else:
                reply = "The bot isn't stopped; it is already taking calls."
        logger.warning("%s RESUME: %s", STOP_LOG, reply.replace("\n", " "))
        self._send(f"\u25b6\ufe0f RESUME  [{self.s.trade_mode.upper()}]\n{reply}")

    async def catch_up_commands(self, history) -> None:
        """Obey a STOP or RESUME sent while the bot was off. `history(since)` -> [(time, text, source)]."""
        if self.switch is None:
            return
        last = self.switch.last()
        since = dt.datetime.fromisoformat(last["at"]) if last else now_ist() - dt.timedelta(days=4)
        try:
            found = [(at, parse_command(text), text, source) for at, text, source in await history(since) if at > since]
        except Exception as exc:
            logger.warning("%s could not read commands sent while the bot was off", STOP_LOG, exc_info=True)
            self._send(f"\u26a0\ufe0f Could not check for STOP or RESUME sent while the bot was off ({exc}).\n"
                       f"Trading is {'STOPPED' if self.stopped_by_user() else 'ON'}. Send the command again if that is wrong.")
            return
        found = [f for f in found if f[1] == "STOP" or (f[1] == "RESUME" and (self.s.resume_in_channel or f[3] != "the channel"))]
        if found:
            at, command, text, source = max(found, key=lambda f: f[0])
            if (command == "STOP") != self.stopped_by_user():
                logger.warning("%s %s was sent at %s while the bot was off", STOP_LOG, command, at)
                await self.handle_command(text, source)

    # ------------------------------------------------------------------ "Avoid All" / "Typing mistake"
    def _posted_calls(self, chat: str | None) -> list[Trade]:
        """Active trades from this channel, oldest first."""
        def same_chat(t: Trade) -> bool:
            ref = t.telegram_message_id or ""
            return not chat or ":" not in ref or ref.rsplit(":", 1)[0] == chat
        return sorted((t for t in self.store.active() if self._mine(t) and same_chat(t)), key=lambda t: t.created_at)

    async def _discard(self, trades: list[Trade], why: str) -> tuple[list[str], list[str], list[str]]:
        """Drop these calls if they aren't bought yet. Returns names of (discarded, bought, unknown)."""
        waiting = [t for t in trades if t.status in (Status.QUEUED, Status.ENTRY_PENDING)]
        sure = dict(zip((t.id for t in waiting), await asyncio.gather(
            *(self._cancel_pending(t, Status.SKIPPED, DISCARDED + why) for t in waiting))))
        gone, bought, unknown = [], [], []
        for t in trades:
            name = f"{self._call_name(t)} @ {t.entry_trigger:g}"
            if not sure.get(t.id, True):
                unknown.append(name)
            elif t.status in Status.IN_POSITION:
                bought.append(name)
            else:
                gone.append(name)
        unique = lambda names: list(dict.fromkeys(names))      # noqa: E731  (a split call is one call)
        return unique(gone), unique(bought), unique(unknown)

    def _report_discard(self, log: str, title: str, text: str, signal_id, decision: str, lines: list[str],
                        gone, bought, unknown, trade: Trade | None) -> None:
        if gone:
            lines.append("Discarded, order cancelled: " + ", ".join(gone))
        if bought:
            lines.append("\U0001f6a8 ALREADY BOUGHT, NOT sold: " + ", ".join(bought)
                         + "\nSL and target stay active. Exit in Kite yourself if you want to get out.")
        if unknown:
            lines.append("\U0001f6a8 ACTION NEEDED: could not confirm the cancel of " + ", ".join(unknown)
                         + ". Check its buy order in Kite.")
        message = "\n".join(lines)
        said = " ".join(text.split())[:120]
        logger.warning("%s %s | message: %r", log, message.replace("\n", " "), said)
        self._decide(signal_id, decision, message, trade.id if trade else None)
        self._send(f"{title}  [{self.s.trade_mode.upper()}]\n{text.strip()[:150]}\n{message}", trade)

    async def _handle_avoid(self, avoid: AvoidCall, text: str, signal, signal_id, chat, reply_to) -> None:
        calls = [t for t in self._posted_calls(chat) if avoid.fits(t.underlying, t.strike, t.option_type)]
        target = signal.key if signal is not None else None     # the message repeats the call to avoid
        if target is None and avoid == AvoidCall() and reply_to and self.signals is not None:
            target = self.signals.key_of_message(reply_to)      # a reply to the call to avoid
        if target is not None:
            calls = [t for t in calls if t.signal_key == target]
        gone, bought, unknown = await self._discard(calls, "channel said avoid")
        lines = [] if calls else [f"No waiting or running call to discard ({target or avoid.names})."]
        if signal is not None:
            lines.append(f"{self._call_text(signal)} in this message is not bought.")
        self._report_discard("[AVOID]", "\U0001f6ab AVOID MESSAGE", text, signal_id, "AVOID", lines,
                             gone, bought, unknown, calls[0] if calls else None)

    async def _handle_mistake(self, text: str, signal_id, chat, reply_to, with_call: bool) -> None:
        """The previous call is wrong: drop it now, so a wrong price can't be bought, and let the next call replace it."""
        previous = self.signals.previous_call(signal_id, chat) if self.signals is not None else None
        key = previous["key"] if previous else None
        entry = previous["entry"] if previous else None
        if reply_to and self.signals is not None:
            replied = self.signals.key_of_message(reply_to)
            if replied and replied != key:
                key, entry = replied, None
        calls = [t for t in self._posted_calls(chat)
                 if t.signal_key == key and (entry is None or abs(t.entry_trigger - entry) < 1e-6)]
        gone, bought, unknown = await self._discard(calls, "channel said typing mistake")
        lines = [] if calls else ["The previous call isn't waiting or running" + (f" ({key})." if key else ".")]
        lines.append("The corrected call is in this message." if with_call else "The next call will replace it.")
        self._correcting = dict(key=key, name=(gone + bought + unknown + [key or "the previous call"])[0], chat=chat,
                                day=now_ist().date(), ids=[t.id for t in calls if t.status in Status.IN_POSITION])
        self._report_discard("[MISTAKE]", "\u270f\ufe0f TYPING MISTAKE", text, signal_id, "MISTAKE", lines,
                             gone, bought, unknown, calls[0] if calls else None)

    def _take_correction(self, signal, chat) -> tuple[dict | None, list[Trade]]:
        """(the call this signal corrects, its trades if the same option is already bought)."""
        fix = self._correcting
        if fix is None or fix["chat"] != chat:
            return None, []
        self._correcting = None
        if fix["day"] != now_ist().date():
            return None, []
        logger.warning("[MISTAKE] %s is replaced by %s", fix["name"], self._call_text(signal))
        held = [t for t in map(self.store.trades.get, fix["ids"]) if t and t.status in Status.IN_POSITION]
        return fix, held if fix["key"] == signal.key else []

    # ------------------------------------------------------------------ "Risky Exit Now @ 160"
    async def _handle_exit_message(self, call: ExitCall, text: str, signal_id, message_ref, reply_to) -> None:
        """Sell the call the message is about at the current price. If it isn't clear which call is
        meant, nothing is sold, its SL/target stay active, and you get an alert."""
        def done(decision: str, message: str, trade: Trade | None = None) -> None:
            logger.warning("%s %s | message: %r", EXIT_LOG, message.replace("\n", " "), said)
            self._decide(signal_id, decision, message, trade.id if trade else None)
            tag = self.index_tag(trade.underlying) + "\n" if trade else ""
            self._send(f"{tag}\U0001f6aa EXIT MESSAGE  [{self.s.trade_mode.upper()}]\n{text.strip()[:120]}\n{message}", trade)

        said = " ".join(text.split())[:120]
        logger.warning("%s message received: %r", EXIT_LOG, said)
        now = now_ist()
        chat = message_ref.rsplit(":", 1)[0] if message_ref and ":" in message_ref else None
        orders = {}
        if any(self._mine(t) and t.status == Status.ENTRY_PENDING for t in self.store.active()):
            try:
                orders = {str(o["order_id"]): o for o in await asyncio.to_thread(self.broker.orders)}
            except Exception:
                logger.warning("Could not read orders for the exit message", exc_info=True)

        def running(t: Trade) -> bool:
            if chat and t.telegram_message_id and ":" in t.telegram_message_id \
                    and t.telegram_message_id.rsplit(":", 1)[0] != chat:
                return False                                   # a call from another channel
            if t.status == Status.ENTRY_PENDING:               # entry reached, but not (fully) bought yet
                o = orders.get(str(t.entry_order_id)) or {}
                return str(o.get("status", "")).upper() == "OPEN" or int(o.get("filled_quantity") or 0) > 0
            return t.status in Status.IN_POSITION

        calls: dict[str, list[Trade]] = {}
        for t in self.store.active():
            if self._mine(t) and running(t):
                calls.setdefault(t.signal_key, []).append(t)
        if not calls:
            done("EXIT_NO_TRADE", "No running trade, nothing to exit.")
            return
        if not self.s.market_open <= now.time() < self.s.market_close:
            done("EXIT_IGNORED", "Market is closed. SL and target stay active.")
            return

        prices = await self._prices({k: v[0] for k, v in calls.items()})
        key, problem = self._which_call(call, calls, prices, reply_to)
        if key is None:
            first = next(iter(calls.values()))[0]
            held = ", ".join(f"{self._call_name(v[0])} (now {prices.get(k) or '?'})" for k, v in calls.items())
            done("EXIT_UNCLEAR", f"\U0001f6a8 NOT SOLD: {problem}\nRunning: {held}\nSL and target are still active. "
                                 "Exit in Kite yourself if you want to get out.", first)
            return
        members = calls[key]
        todo = [t for t in members if t.status != Status.EXITING]
        if not todo:
            done("EXIT_ALREADY", f"{self._call_name(members[0])} is already being sold.", members[0])
            return
        ltp = prices.get(key) or call.price
        if not ltp:
            done("EXIT_UNCLEAR", f"\U0001f6a8 NOT SOLD: no price for {self._call_name(todo[0])}. "
                                 "SL and target are still active.", todo[0])
            return
        done("EXIT_SIGNAL", f"Selling {self._call_name(todo[0])} at the current price (about {ltp:g}).", todo[0])
        for t in todo:
            t.exit_message = said
        await asyncio.gather(*(self._exit_now(t, ltp) for t in todo))

    def _mention_alert(self, text: str) -> None:
        """The channel talks about exiting/risk but doesn't clearly say to sell: tell the user, don't sell."""
        live = [t for t in self.store.active() if self._mine(t) and t.status in (Status.PROTECTING, Status.PROTECTED)]
        if live:
            names = ", ".join(sorted({self._call_name(t) for t in live}))
            logger.warning("%s unclear message, %s NOT sold: %r", EXIT_LOG, names, " ".join(text.split())[:120])
            self._send(f"\u2139\ufe0f CHECK THIS MESSAGE  [{self.s.trade_mode.upper()}]\n{text.strip()[:200]}\n"
                       f"It mentions exit/risk but isn't a clear instruction to sell. {names} is NOT sold; "
                       "SL and target stay active.", live[0])

    @staticmethod
    def _call_name(t: Trade) -> str:
        return f"{t.underlying} {t.strike} {t.option_type}"

    async def _prices(self, trades: dict[str, Trade]) -> dict[str, float]:
        if self._offline_paper:
            return {k: t.avg_fill_price for k, t in trades.items() if t.avg_fill_price}
        insts = {k: self._instrument(t) for k, t in trades.items()}
        try:
            quotes = await asyncio.to_thread(self.broker.day_quotes, list(insts.values()))
            return {k: quotes[i.key]["ltp"] for k, i in insts.items() if i.key in quotes}
        except Exception as exc:
            logger.warning("Could not read quotes (%s); trying last prices", exc)
        out = {}
        for k, inst in insts.items():
            try:
                out[k] = await asyncio.to_thread(self.broker.ltp, inst)
            except Exception:
                logger.warning("No price for %s", inst.key, exc_info=True)
        return out

    def _which_call(self, call: ExitCall, calls: dict[str, list[Trade]], prices: dict[str, float],
                    reply_to: str | None) -> tuple[str | None, str]:
        """(call to sell, '') or (None, why it isn't clear)."""
        fits = {k: v for k, v in calls.items() if call.fits(v[0].underlying, v[0].strike, v[0].option_type)}
        if not fits:
            return None, "the message is about a different call than the one(s) running."
        calls = fits
        if call.strike is None and reply_to and self.signals is not None:
            replied = self.signals.key_of_message(reply_to)    # the message is a reply to the call itself
            if replied is not None:
                return (replied, "") if replied in calls else (None, f"the message is about {replied}, which isn't running.")
        if len(calls) == 1:
            return next(iter(calls)), ""       # an exit message is always for the call that is live in the account
        if call.price is None:
            return None, "the message has no price and more than one call is running."
        near = max(10.0, 0.10 * call.price)
        gaps = sorted((abs(p - call.price), k) for k, p in prices.items() if k in calls)
        close = [(g, k) for g, k in gaps if g <= near]
        if not close:
            return None, f"more than one call is running and none is near {call.price:g}."
        if len(close) > 1 and close[1][0] - close[0][0] < 3:
            return None, f"two running calls are near {call.price:g}."
        return close[0][1], ""

    async def _exit_now(self, trade: Trade, ltp: float) -> None:
        self._busy.add(trade.id)          # the monitor must not react to the GTT we delete here
        try:
            await self._exit_now_locked(trade, ltp)
        except Exception as exc:
            logger.exception("[%s] exit on message failed", trade.id)
            self._finish(trade, Status.NEEDS_REVIEW, f"exit on channel message failed: {exc} - CHECK KITE NOW",
                         logging.CRITICAL)
        finally:
            self._busy.discard(trade.id)

    async def _exit_now_locked(self, trade: Trade, ltp: float) -> None:
        inst = self._instrument(trade)
        if trade.status == Status.ENTRY_PENDING and not await self._stop_entry(trade):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPLACE_CANCEL_WAIT_SECONDS
        while trade.status == Status.PROTECTING and loop.time() < deadline:
            await asyncio.sleep(0.2)      # its GTT is being placed at this very moment
        if trade.status != Status.PROTECTED:
            return                        # already exiting, closed, or flagged for review

        # 1. Remove the SL/target GTT first: selling while it is active could sell twice.
        error = None
        try:
            await asyncio.to_thread(self.broker.delete_gtt, trade.gtt_id)
        except Exception as exc:
            error = exc
        try:
            gtt = await asyncio.to_thread(self.broker.gtt_status, trade.gtt_id)
            state = str(gtt.get("status", "")).lower()
        except Exception as exc:
            gtt, state = {}, "" if error is None else f"unknown ({exc})"
        if state == "triggered":          # SL/target fired in the same moment: that order sells it
            logger.warning("%s [%s] SL/target had just triggered in Kite; following that order instead", EXIT_LOG, trade.id)
            self._start_exit(trade, gtt.get("exit_order_id"), "GTT triggered while handling the exit message")
            return
        if error is not None and state not in ("deleted", "cancelled"):
            self._alert_not_sold(trade, f"could not remove the SL/target GTT ({error}); it is still in place")
            return
        self._event("GTT_DELETED", trade, gtt_id=trade.gtt_id)

        # 2. Sell only what is really there and not already being sold.
        try:
            positions = await asyncio.to_thread(self.broker.positions)
            orders = await asyncio.to_thread(self.broker.orders)
        except Exception as exc:
            await self._restore_gtt(trade, inst, ltp, f"could not check the position ({exc})")
            return
        net = sum(int(p.get("quantity") or 0) for p in positions
                  if p.get("tradingsymbol") == trade.tradingsymbol and p.get("exchange") == trade.exchange)
        selling = 0
        if not isinstance(self.broker, PaperBroker):
            ours = {str(t.exit_order_id) for t in self.store.active() if t.id != trade.id and t.exit_order_id}
            selling = sum(int(o.get("quantity") or 0) - int(o.get("filled_quantity") or 0) for o in orders
                          if o.get("tradingsymbol") == trade.tradingsymbol and str(o.get("order_id")) not in ours
                          and str(o.get("transaction_type")).upper() == "SELL"
                          and str(o.get("status", "")).upper() not in TERMINAL)
        if net - selling < trade.filled_quantity:
            self._finish(trade, Status.NEEDS_REVIEW,
                         f"exit message: Kite shows {net} qty ({selling} already being sold) but this trade has "
                         f"{trade.filled_quantity}. Nothing sold and its GTT is removed - CHECK KITE", logging.CRITICAL)
            return

        # 3. Sell at the current price. The LIMIT is only the lowest price accepted: Kite fills a sell at the best
        # price on offer, so this sells at CMP. The room below makes it fill even if the price is dropping.
        if not self._offline_paper:
            try:
                ltp = await asyncio.to_thread(self.broker.ltp, inst)      # as fresh as possible
            except Exception as exc:
                logger.warning("[%s] no fresh price before the exit (%s); using %s", trade.id, exc, ltp)
        price = max(inst.tick_size, inst.round_down(ltp - self.s.exit_message_buffer))
        try:
            oid = await asyncio.to_thread(self.broker.place_exit_now, inst, trade.filled_quantity,
                                          self.s.order_product, price, trade.id)
        except Exception as exc:
            # A timeout can still mean Kite accepted it. If that can't be ruled out, don't add another sell.
            try:
                found = [o for o in await asyncio.to_thread(self.broker.orders) if o.get("tag") == trade.id
                         and str(o.get("transaction_type")).upper() == "SELL"
                         and str(o.get("status", "")).upper() not in ("REJECTED", "CANCELLED")]
            except Exception:
                self._finish(trade, Status.NEEDS_REVIEW, f"exit message: sell order state unknown ({exc}), no SL in "
                             "place - CHECK KITE NOW", logging.CRITICAL)
                return
            if not found:
                await self._restore_gtt(trade, inst, ltp, f"sell order failed ({exc})")
                return
            oid = str(found[-1]["order_id"])
        logger.warning("%s [%s] sell order %s placed: %s %s qty, price now %g, lowest accepted %g%s", EXIT_LOG, trade.id,
                       oid, self._call_name(trade), trade.filled_quantity, ltp, price, self._slice_label(trade))
        self._start_exit(trade, oid, f"{EXIT_MESSAGE_REASON}; LTP {ltp:g}, exit LIMIT @ {price}")

    async def _stop_entry(self, trade: Trade) -> bool:
        """Cancel an entry that isn't completely bought. True if some of it was bought and must be sold."""
        try:
            await asyncio.to_thread(self.broker.cancel_order, trade.entry_order_id)
        except Exception:
            logger.warning("[%s] cancel failed; checking order state", trade.id, exc_info=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPLACE_CANCEL_WAIT_SECONDS
        while trade.status == Status.ENTRY_PENDING:
            try:
                orders = {str(o["order_id"]): o for o in await asyncio.to_thread(self.broker.orders)}
                order = orders.get(str(trade.entry_order_id)) or {}
            except Exception:
                order = {}
            if trade.status != Status.ENTRY_PENDING:
                break
            if str(order.get("status", "")).upper() in TERMINAL:
                filled = int(order.get("filled_quantity") or 0)
                if not filled:
                    self._finish(trade, Status.NO_FILL, "entry cancelled: channel said to exit")
                    return False
                await self._protect(trade, filled, float(order.get("average_price") or 0))
                break
            if loop.time() >= deadline:
                self._alert_not_sold(trade, "could not confirm that the entry order was cancelled")
                return False
            await asyncio.sleep(1)
        return True

    async def _restore_gtt(self, trade: Trade, inst: Instrument, ltp: float, why: str) -> None:
        """The sell didn't go through: put the SL/target back so the position isn't left open without one."""
        p = self.s.for_underlying(trade.underlying)
        sl_limit = max(inst.tick_size, inst.round_down(trade.sl_trigger - p.sl_limit_buffer))
        try:
            trade.gtt_id = await asyncio.to_thread(
                self.broker.place_oco_gtt, inst, trade.filled_quantity, self.s.order_product, ltp,
                trade.sl_trigger, sl_limit, trade.target_price, trade.target_price)
        except Exception as exc:
            self._finish(trade, Status.NEEDS_REVIEW, f"exit message: {why}, and the SL could not be put back ({exc}). "
                         f"{trade.filled_quantity} qty HAS NO SL - EXIT IN KITE NOW", logging.CRITICAL)
            return
        self._event("GTT_PLACED", trade, gtt_id=trade.gtt_id, note="restored after a failed exit")
        self.store.save(trade)
        self._alert_not_sold(trade, f"{why}; the SL and target were put back")

    def _alert_not_sold(self, trade: Trade, why: str) -> None:
        logger.critical("%s [%s] NOT SOLD %s: %s", EXIT_LOG, trade.id, self._call_name(trade), why)
        self._event("EXIT_MESSAGE_FAILED", trade, reason=why)
        self._send(f"{self.index_tag(trade.underlying)}\n\U0001f6a8 ACTION NEEDED  [{self.s.trade_mode.upper()}]\n"
                   f"{self._call_name(trade)}{self._slice_label(trade)} was NOT sold: {why}.\n"
                   "Exit in Kite yourself if you want to get out.", trade)

    async def _find_order_by_tag(self, tag: str) -> str | None:
        try:
            orders = await asyncio.to_thread(self.broker.orders)
        except Exception:
            return None
        for order in orders:
            if order.get("tag") == tag:
                return str(order["order_id"])
        return None

    # ------------------------------------------------------------------ monitoring
    async def _monitor_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stopping:
            try:
                await self._check_entries()
                await self._check_exits()
                if loop.time() - self._last_gtt_check >= GTT_CHECK_EVERY_SECONDS:
                    self._last_gtt_check = loop.time()
                    await self._check_gtts()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Monitor loop error (will retry)")
            await asyncio.sleep(self.s.poll_interval_seconds)

    async def _check_entries(self, force_final: bool = False) -> None:
        pending = [t for t in self.store.active() if self._mine(t) and t.status == Status.ENTRY_PENDING]
        if not pending:
            return
        orders = {str(o["order_id"]): o for o in await asyncio.to_thread(self.broker.orders)}
        now = now_ist()

        for trade in pending:
            order = orders.get(str(trade.entry_order_id))
            if order is None or trade.id in self._busy or trade.status != Status.ENTRY_PENDING:
                continue
            status = str(order.get("status", "")).upper()
            filled = int(order.get("filled_quantity") or 0)
            avg = float(order.get("average_price") or 0)

            if status == "COMPLETE":
                await self._protect(trade, filled, avg)
                continue
            if status in TERMINAL:  # CANCELLED / REJECTED
                if filled > 0:
                    await self._protect(trade, filled, avg)
                else:
                    self._finish(trade, Status.NO_FILL,
                                 f"entry {status.lower()}: {order.get('status_message') or 'no reason given'}")
                continue
            if force_final:
                if filled > 0:
                    logger.critical("[%s] %s still open with %s filled at shutdown - CHECK KITE", trade.id,
                                    trade.entry_order_id, filled)
                continue

            # Still open / trigger pending
            cancel_reason = None
            placed = dt.datetime.fromisoformat(trade.entry_placed_at) if trade.entry_placed_at else now
            if now.time() >= self.s.entry_cancel_time:
                cancel_reason = f"entry cutoff {self.s.entry_cancel_time:%H:%M}"
            elif trade.market_entry and (now - placed).total_seconds() >= self.s.for_underlying(
                    trade.underlying).market_entry_timeout_seconds:
                cancel_reason = (f"market entry not filled within "
                                 f"{self.s.for_underlying(trade.underlying).market_entry_timeout_seconds}s "
                                 f"(price ran above limit {trade.entry_limit})")
            elif filled > 0:
                if trade.first_partial_at is None:
                    trade.first_partial_at = now.isoformat(timespec="seconds")
                    self.store.save(trade)
                    logger.info("[%s] Partial fill %s/%s @ %s", trade.id, filled, trade.quantity, avg)
                    self._event("PARTIAL_FILL", trade, filled=filled, quantity=trade.quantity, avg_price=avg)
                elif (now - dt.datetime.fromisoformat(trade.first_partial_at)).total_seconds() >= self.s.partial_fill_wait_seconds:
                    cancel_reason = f"partial fill {filled}/{trade.quantity} for {self.s.partial_fill_wait_seconds}s"

            if cancel_reason and trade.note != "cancel requested":
                logger.info("[%s] Cancelling entry %s (%s)", trade.id, trade.entry_order_id, cancel_reason)
                trade.note = "cancel requested"
                self._event("CANCEL_REQUESTED", trade, order_id=trade.entry_order_id, reason=cancel_reason)
                self.store.save(trade)
                try:
                    await asyncio.to_thread(self.broker.cancel_order, trade.entry_order_id)
                except Exception:
                    logger.warning("[%s] cancel failed; will re-check order state", trade.id, exc_info=True)
                    trade.note = None

    async def _protect(self, trade: Trade, filled: int, avg: float) -> None:
        trade.filled_quantity, trade.avg_fill_price = filled, avg
        trade.filled_at = now_ist().isoformat(timespec="seconds")
        self._event("ENTRY_FILLED", trade, order_id=trade.entry_order_id, filled=filled, avg_price=avg)
        if avg <= 0:
            self._finish(trade, Status.NEEDS_REVIEW, f"filled {filled} but no average price - ADD SL/TARGET MANUALLY",
                         logging.CRITICAL)
            return
        self._finish(trade, Status.PROTECTING, None)
        inst = self._instrument(trade)
        p = self.s.for_underlying(trade.underlying)

        if trade.signal_target and not trade.market_entry:
            # A message target is relative to the planned entry; after a market entry above
            # that price the target is always fill + TARGET_POINTS.
            target = inst.round_up(trade.signal_target)
            trade.target_source = "message"
        else:
            target = inst.round_up(avg + p.target_points)
            trade.target_source = f"fill+{p.target_points:g}"
        # e.g. message SL 180 -> trigger 179 (SL_TRIGGER_OFFSET=1) -> sell limit 177 (SL_LIMIT_BUFFER=2)
        sl_trigger = inst.round_down(trade.stoploss - p.sl_trigger_offset)
        sl_limit = max(inst.tick_size, inst.round_down(sl_trigger - p.sl_limit_buffer))
        trade.target_price = target
        trade.sl_trigger = sl_trigger
        logger.info("[%s] Filled %s @ %s -> OCO: SL %s (limit %s) / target %s", trade.id, filled, avg,
                    sl_trigger, sl_limit, target)

        try:
            ltp = avg if self._offline_paper else await asyncio.to_thread(self.broker.ltp, inst)
        except Exception:
            ltp = avg
            logger.warning("[%s] LTP unavailable; using fill price %s for the GTT", trade.id, avg)

        try:
            if ltp <= sl_trigger:
                price = max(inst.tick_size, inst.round_down(ltp - p.sl_limit_buffer))
                oid = await asyncio.to_thread(self.broker.place_exit_now, inst, filled, self.s.order_product, price, trade.id)
                self._start_exit(trade, oid, f"LTP {ltp} already at/below SL at fill; exit LIMIT @ {price}")
            elif ltp >= target:
                oid = await asyncio.to_thread(self.broker.place_exit_now, inst, filled, self.s.order_product, target, trade.id)
                self._start_exit(trade, oid, f"LTP {ltp} already at/above target at fill; exit LIMIT @ {target}")
            else:
                trade.gtt_id = await asyncio.to_thread(
                    self.broker.place_oco_gtt, inst, filled, self.s.order_product, ltp,
                    sl_trigger, sl_limit, target, target,
                )
                self._event("GTT_PLACED", trade, gtt_id=trade.gtt_id, quantity=filled, ltp=ltp, sl_trigger=sl_trigger,
                            sl_limit=sl_limit, target=target)
                self._finish(trade, Status.PROTECTED, None)
                logger.info("[%s] OCO GTT %s active", trade.id, trade.gtt_id)
        except Exception as exc:
            self._finish(trade, Status.NEEDS_REVIEW,
                         f"POSITION {inst.key} qty {filled} IS UNPROTECTED - GTT/exit failed: {exc}", logging.CRITICAL)

    def _start_exit(self, trade: Trade, exit_order_id: str | None, reason: str) -> None:
        trade.exit_order_id = exit_order_id
        trade.exit_reason = reason
        trade.exit_started_at = now_ist().isoformat(timespec="seconds")
        self._event("EXIT_STARTED", trade, exit_order_id=exit_order_id, reason=reason)
        self._finish(trade, Status.EXITING, None)
        logger.info("[%s] Exiting: %s (exit order %s)", trade.id, reason, exit_order_id or "unknown yet")

    async def _check_gtts(self) -> None:
        for trade in [t for t in self.store.active() if self._mine(t) and t.status == Status.PROTECTED]:
            gtt_id = trade.gtt_id
            try:
                gtt = await asyncio.to_thread(self.broker.gtt_status, gtt_id)
            except Exception:
                logger.warning("[%s] could not read GTT %s", trade.id, trade.gtt_id, exc_info=True)
                continue
            if trade.id in self._busy or trade.status != Status.PROTECTED or trade.gtt_id != gtt_id:
                continue    # it is being exited on a channel message
            status = str(gtt.get("status", "")).lower()
            if status == "active":
                continue
            if status == "triggered":
                leg = gtt.get("leg")
                self._start_exit(trade, gtt.get("exit_order_id"), f"GTT triggered{f' ({leg})' if leg else ''}")
            else:
                self._finish(trade, Status.NEEDS_REVIEW, f"GTT {trade.gtt_id} is {status} - position may be unprotected",
                             logging.CRITICAL)

    async def _check_exits(self) -> None:
        """An exit is only done when its order is COMPLETE and Kite shows the position flat."""
        exiting = [t for t in self.store.active() if self._mine(t) and t.status == Status.EXITING]
        if not exiting:
            return
        orders = {str(o["order_id"]): o for o in await asyncio.to_thread(self.broker.orders)}
        positions = await asyncio.to_thread(self.broker.positions)
        now = now_ist()

        for trade in exiting:
            exit_price = None
            order = orders.get(str(trade.exit_order_id)) if trade.exit_order_id else None
            if order is not None:
                status = str(order.get("status", "")).upper()
                if status in ("REJECTED", "CANCELLED"):
                    self._finish(trade, Status.NEEDS_REVIEW,
                                 f"exit order {trade.exit_order_id} {status.lower()} "
                                 f"({order.get('status_message') or 'no reason'}) - POSITION STILL OPEN, EXIT MANUALLY",
                                 logging.CRITICAL)
                    continue
                if status == "COMPLETE":
                    exit_price = float(order.get("average_price") or 0) or None

            net = sum(int(p.get("quantity") or 0) for p in positions
                      if p.get("tradingsymbol") == trade.tradingsymbol and p.get("exchange") == trade.exchange)
            others = sum(t.filled_quantity for t in self.store.active()
                         if t.id != trade.id and t.tradingsymbol == trade.tradingsymbol
                         and t.status in Status.IN_POSITION and self._mine(t))
            flat = net <= others
            order_done = (trade.exit_order_id is None) or (exit_price is not None)

            if flat and order_done:
                trade.exit_price = exit_price
                trade.exited_at = now.isoformat(timespec="seconds")
                if exit_price is not None and trade.avg_fill_price:
                    trade.pnl_points = round(exit_price - trade.avg_fill_price, 2)
                    trade.pnl = round(trade.pnl_points * trade.filled_quantity, 2)
                detail = f"{trade.exit_reason}; exit filled @ {exit_price}, position flat"
                trade.exit_reason = self._exit_label(trade)
                self._event("EXIT_FILLED", trade, exit_order_id=trade.exit_order_id, exit_price=exit_price,
                            net_qty=net, pnl=trade.pnl)
                self._finish(trade, Status.CLOSED, detail)
                logger.info("[%s] P&L %s", trade.id, trade.pnl)
                if trade.exit_reason == "EXIT_MESSAGE":
                    logger.warning("%s [%s] SOLD %s: %s qty, bought %s, sold %s, P&L %s | because the channel said %r",
                                   EXIT_LOG, trade.id, self._call_name(trade), trade.filled_quantity,
                                   trade.avg_fill_price, trade.exit_price, self._money(trade.pnl), trade.exit_message)
                continue

            started = dt.datetime.fromisoformat(trade.exit_started_at) if trade.exit_started_at else now
            elapsed = (now - started).total_seconds()

            # Exit order still open: chase it down to just below the current price.
            if (elapsed < self.s.exit_fill_timeout_seconds and order is not None and exit_price is None
                    and await self._maybe_chase_exit(trade, now, elapsed)):
                continue

            if elapsed >= self.s.exit_fill_timeout_seconds or (
                    trade.exit_chase_count >= self.s.exit_chase_max_tries and self._since_last_chase(trade, now)
                    >= self.s.exit_chase_interval_seconds):
                self._finish(trade, Status.NEEDS_REVIEW,
                             f"exit not confirmed after {int(elapsed)}s and {trade.exit_chase_count} price change(s) "
                             f"(order {trade.exit_order_id}, net qty {net}). CHECK KITE AND EXIT MANUALLY",
                             logging.CRITICAL)

    @staticmethod
    def _exit_label(trade: Trade) -> str:
        """Short exit category for reports: TARGET / STOPLOSS / IMMEDIATE_* / UNKNOWN."""
        reason = trade.exit_reason or ""
        if reason.startswith(EXIT_MESSAGE_REASON):
            return "EXIT_MESSAGE"
        if "at fill" in reason:
            return "IMMEDIATE_SL" if "SL" in reason else "IMMEDIATE_TARGET"
        if trade.exit_price is None:
            return "UNKNOWN"
        if trade.target_price is not None and trade.exit_price >= trade.target_price - (trade.tick_size or 0.05) / 2:
            return "TARGET"
        if trade.avg_fill_price is not None and trade.exit_price < trade.avg_fill_price:
            return "STOPLOSS"
        return "OTHER"

    @staticmethod
    def _since_last_chase(trade: Trade, now: dt.datetime) -> float:
        if not trade.exit_last_chase_at:
            return float("inf")
        return (now - dt.datetime.fromisoformat(trade.exit_last_chase_at)).total_seconds()

    async def _maybe_chase_exit(self, trade: Trade, now: dt.datetime, elapsed: float) -> bool:
        """Move the exit LIMIT to LTP - EXIT_CHASE_OFFSET. Returns True if a modify was sent."""
        s = self.s.for_underlying(trade.underlying)
        if trade.exit_chase_count >= s.exit_chase_max_tries or elapsed < s.exit_chase_after_seconds:
            return False
        if self._since_last_chase(trade, now) < s.exit_chase_interval_seconds:
            return True  # waiting between chase steps
        inst = self._instrument(trade)
        try:
            ltp = await asyncio.to_thread(self.broker.ltp, inst)
        except Exception:
            logger.warning("[%s] no LTP for exit chase", trade.id, exc_info=True)
            return False
        price = max(inst.tick_size, inst.round_down(ltp - s.exit_chase_offset))
        try:
            await asyncio.to_thread(self.broker.modify_price, trade.exit_order_id, price)
        except Exception as exc:
            logger.warning("[%s] exit chase modify failed: %s", trade.id, exc)
            return False
        trade.exit_chase_count += 1
        trade.exit_last_chase_at = now.isoformat(timespec="seconds")
        self._event("EXIT_CHASE", trade, exit_order_id=trade.exit_order_id, new_price=price, ltp=ltp,
                    step=trade.exit_chase_count)
        self.store.save(trade)
        logger.warning("[%s] Exit %s not filled; moved limit to %s (LTP %s) - chase %d/%d", trade.id,
                       trade.exit_order_id, price, ltp, trade.exit_chase_count, s.exit_chase_max_tries)
        return True

    # ------------------------------------------------------------------ reporting
    def summary(self) -> str:
        today = now_ist().date().isoformat()
        rows = [t for t in self.store.trades.values() if t.created_at[:10] == today and self._mine(t)]
        if not rows:
            return "No trades today."
        lines = []
        for t in rows:
            if t.status == Status.CLOSED:
                icon = "\U0001f7e2" if (t.pnl or 0) > 0 else "\U0001f534" if (t.pnl or 0) < 0 else "\u26aa"
            else:
                icon = {"NEEDS_REVIEW": "\U0001f6a8", "SKIPPED": "\u23ed", "NO_FILL": "\u2716\ufe0f",
                        "REPLACED": "\u270f\ufe0f"}.get(t.status, "\u23f3")
            pnl = f" {self._money(t.pnl)}" if t.pnl is not None else ""
            lines.append(f"{self.index_tag(t.underlying)} {icon} {t.tradingsymbol or t.signal_key}{self._slice_label(t)} {t.status}"
                         f"{f' {t.exit_reason}' if t.status == Status.CLOSED else ''}{pnl}  [{t.id}]")
        return "\n".join(lines + [self._day_line()])
