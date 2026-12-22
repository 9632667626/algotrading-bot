"""Look up the exact Kite tradingsymbol, lot size and tick size for a signal.

The instrument list is downloaded once per day per exchange and cached, so each
signal is resolved in microseconds instead of re-downloading ~100k rows.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable

from .config import now_ist

logger = logging.getLogger(__name__)

# BSE index options (SENSEX, BANKEX) trade on BFO, NSE ones on NFO.
EXCHANGE_FOR = {
    "NIFTY": "NFO",
    "BANKNIFTY": "NFO",
    "FINNIFTY": "NFO",
    "MIDCPNIFTY": "NFO",
    "SENSEX": "BFO",
    "BANKEX": "BFO",
}


@dataclass(frozen=True)
class Instrument:
    tradingsymbol: str
    exchange: str
    lot_size: int
    tick_size: float
    expiry: dt.date
    instrument_token: int | None = None

    @property
    def key(self) -> str:
        return f"{self.exchange}:{self.tradingsymbol}"

    def _round(self, price: float, mode) -> float:
        tick = Decimal(str(self.tick_size))
        value = (Decimal(str(price)) / tick).to_integral_value(rounding=mode) * tick
        return float(value)

    def round_up(self, price: float) -> float:
        return self._round(price, ROUND_CEILING)

    def round_down(self, price: float) -> float:
        return self._round(price, ROUND_FLOOR)

    def round_nearest(self, price: float) -> float:
        return self._round(price, ROUND_HALF_UP)


def _as_date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value:
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


class InstrumentResolver:
    def __init__(self, fetch_instruments: Callable[[str], list[dict]]):
        """fetch_instruments(exchange) -> list of Kite instrument rows."""
        self._fetch = fetch_instruments
        self._cache: dict[str, tuple[dt.date, list[dict]]] = {}
        self._lock = threading.Lock()

    def _rows(self, exchange: str) -> list[dict]:
        today = now_ist().date()
        with self._lock:
            cached = self._cache.get(exchange)
            if cached and cached[0] == today:
                return cached[1]
            rows = self._fetch(exchange)
            if not rows:
                raise RuntimeError(f"Kite returned an empty instrument list for {exchange}")
            self._cache[exchange] = (today, rows)
            logger.info("Loaded %d %s instruments (cached for today)", len(rows), exchange)
            return rows

    def preload(self, underlyings=("NIFTY",)) -> None:
        """Download instrument lists at startup. A failure here is logged, not fatal: the list is
        fetched again when the first signal for that exchange arrives."""
        for exchange in sorted({EXCHANGE_FOR[u] for u in underlyings if u in EXCHANGE_FOR}):
            try:
                self._rows(exchange)
            except Exception as exc:
                logger.warning("Could not preload %s instruments (%s); will retry on the first signal", exchange, exc)

    def resolve(self, underlying: str, strike: int, option_type: str) -> Instrument:
        """Nearest expiry (today or later) option for the given strike/type."""
        exchange = EXCHANGE_FOR.get(underlying)
        if exchange is None:
            raise ValueError(f"Unsupported underlying {underlying}")
        today = now_ist().date()

        candidates = []
        for row in self._rows(exchange):
            if str(row.get("name", "")).upper() != underlying:
                continue
            if str(row.get("instrument_type", "")).upper() != option_type:
                continue
            try:
                if int(round(float(row.get("strike", 0)))) != strike:
                    continue
            except (TypeError, ValueError):
                continue
            expiry = _as_date(row.get("expiry"))
            if expiry is None or expiry < today:
                continue
            candidates.append((expiry, row))

        if not candidates:
            raise LookupError(
                f"No {exchange} option found for {underlying} {strike}{option_type} with expiry on/after {today}"
            )

        expiry, row = min(candidates, key=lambda c: c[0])
        inst = Instrument(
            tradingsymbol=row["tradingsymbol"],
            exchange=row.get("exchange") or exchange,
            lot_size=int(row.get("lot_size") or 1),
            tick_size=float(row.get("tick_size") or 0.05),
            expiry=expiry,
            instrument_token=row.get("instrument_token"),
        )
        logger.info(
            "Resolved %s%s%s -> %s (expiry %s, lot %s, tick %s)",
            underlying, strike, option_type, inst.key, expiry, inst.lot_size, inst.tick_size,
        )
        return inst
