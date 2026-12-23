"""Trade record + status values.

Trades are stored in SQLite by algobot.db.TradeRepository. The JSON TradeStore below is
kept only so an existing data/trades.json can be imported the first time the database is
created (and for offline experiments).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import now_ist

logger = logging.getLogger(__name__)


class Status:
    QUEUED = "QUEUED"                    # waiting for market open
    ENTRY_PENDING = "ENTRY_PENDING"      # entry order at broker, not (fully) filled
    PROTECTING = "PROTECTING"            # filled, GTT being placed right now
    PROTECTED = "PROTECTED"              # OCO GTT active
    EXITING = "EXITING"                  # exit order placed, waiting for it to fill
    CLOSED = "CLOSED"                    # exit filled and position is flat
    NO_FILL = "NO_FILL"                  # entry cancelled/rejected/expired without a fill
    SKIPPED = "SKIPPED"                  # never sent to the broker
    NEEDS_REVIEW = "NEEDS_REVIEW"        # position may be unprotected - check Kite manually
    REPLACED = "REPLACED"                # pending entry cancelled because a new price came for the same strike

    ACTIVE = {QUEUED, ENTRY_PENDING, PROTECTING, PROTECTED, EXITING}
    IN_POSITION = {PROTECTING, PROTECTED, EXITING}


@dataclass
class Trade:
    id: str
    signal_key: str
    underlying: str
    strike: int
    option_type: str
    entry_trigger: float
    stoploss: float
    mode: str
    signal_id: int | None = None
    group_id: str | None = None           # set when one call is split into several orders (freeze limit)
    slice_no: int | None = None
    slice_count: int | None = None
    signal_target: float | None = None
    target_source: str | None = None      # "message" or "fill+N"
    status: str = Status.QUEUED
    tradingsymbol: str | None = None
    exchange: str | None = None
    expiry: str | None = None
    lot_size: int | None = None
    tick_size: float | None = None
    quantity: int | None = None
    requested_lots: int | None = None     # configured lots, set only when funds reduced the order
    order_trigger: float | None = None    # the buy trigger sent to Kite: entry_trigger + ENTRY_TRIGGER_OFFSET
    entry_order_id: str | None = None
    entry_order_type: str | None = None
    entry_limit: float | None = None
    entry_placed_at: str | None = None
    ltp_at_signal: float | None = None
    market_entry: bool = False   # price was already above the trigger, bought at market
    filled_quantity: int = 0
    avg_fill_price: float | None = None
    filled_at: str | None = None
    first_partial_at: str | None = None
    gtt_id: str | None = None
    target_price: float | None = None
    exit_order_id: str | None = None
    exit_started_at: str | None = None
    exit_chase_count: int = 0
    exit_last_chase_at: str | None = None
    sl_trigger: float | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    exit_message: str | None = None       # the channel message that made the bot sell ("Risky Exit")
    exited_at: str | None = None
    pnl: float | None = None
    pnl_points: float | None = None
    note: str | None = None
    telegram_message_id: str | None = None
    created_at: str = field(default_factory=lambda: now_ist().isoformat(timespec="seconds"))
    updated_at: str = field(default_factory=lambda: now_ist().isoformat(timespec="seconds"))


class TradeStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.trades: dict[str, Trade] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            backup = self.path.with_suffix(".corrupt.json")
            self.path.replace(backup)
            logger.error("State file was unreadable; moved it to %s and started fresh", backup)
            return
        fields = Trade.__dataclass_fields__
        for item in raw:
            trade = Trade(**{k: v for k, v in item.items() if k in fields})
            self.trades[trade.id] = trade

    def save(self, trade: Trade | None = None) -> None:
        with self._lock:
            if trade is not None:
                trade.updated_at = now_ist().isoformat(timespec="seconds")
                self.trades[trade.id] = trade
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(t) for t in self.trades.values()], indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def active(self) -> list[Trade]:
        return [t for t in self.trades.values() if t.status in Status.ACTIVE]

    def active_for_key(self, key: str, mode: str) -> list[Trade]:
        """Trades for this strike/type that are still running (any day - an NRML position can carry over)."""
        return [t for t in self.trades.values()
                if t.signal_key == key and t.mode == mode and t.status in Status.ACTIVE]
