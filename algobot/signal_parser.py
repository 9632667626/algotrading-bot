"""Turn a Telegram message into a trade signal.

Handles messages such as:

    Nifty 23500PE
    Good Above @ 180
    Sl : 160

and small variations: extra spaces/blank lines, any case, "SL:160", "Sl - 160",
"@180", "Above 180", "Buy above 180", an optional "Target: 162", "Nifty 23500 PE", "BankNifty 51000CE".
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Underlying name as written in messages -> Kite instrument "name"
_UNDERLYINGS = {
    "NIFTY": "NIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY",
    "SENSEX": "SENSEX",
    "BANKEX": "BANKEX",
}

_NUM = r"(\d[\d,]*(?:\.\d+)?)"

_INSTRUMENT_RE = re.compile(
    r"\b(bank\s*nifty|fin\s*nifty|midcp\s*nifty|nifty|sensex|bankex)\s*-?\s*(\d{3,6})\s*(ce|pe)\b",
    re.IGNORECASE,
)
_ENTRY_RE = re.compile(
    r"\b(?:good\s*above|buy\s*above|above|entry|buy)\s*(?:@|at|:|-)?\s*" + _NUM,
    re.IGNORECASE,
)
_TARGET_RE = re.compile(
    r"\b(?:targets?|tgt|tp)\s*(?:@|at|:|-|=)?\s*" + _NUM,
    re.IGNORECASE,
)
_SL_RE = re.compile(
    r"\b(?:sl|stop\s*-?\s*loss|stoploss)\s*(?:@|at|:|-|=)?\s*" + _NUM,
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Signal:
    underlying: str
    strike: int
    option_type: str  # CE | PE
    entry_trigger: float
    stoploss: float
    target: float | None = None  # only if the message gives one
    raw_text: str = ""

    @property
    def key(self) -> str:
        """Identity used for duplicate detection, e.g. NIFTY23500PE."""
        return f"{self.underlying}{self.strike}{self.option_type}"


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def parse_signal(text: str | None) -> Signal | None:
    """Return a Signal, or None if the message is not a valid signal."""
    if not text:
        return None

    flat = re.sub(r"\s+", " ", text).strip()

    inst = _INSTRUMENT_RE.search(flat)
    if not inst:
        return None

    # Look for entry/SL only after the instrument, so the strike is never read as a price.
    rest = flat[inst.end():]
    sl = _SL_RE.search(rest)
    target = _TARGET_RE.search(rest)
    # Entry must not be read from inside the SL or target phrase.
    entry_area = rest
    for m in sorted((x for x in (sl, target) if x), key=lambda x: x.start(), reverse=True):
        entry_area = entry_area[: m.start()] + " " + entry_area[m.end():]
    entry = _ENTRY_RE.search(entry_area)
    if not entry or not sl:
        return None

    underlying = _UNDERLYINGS[re.sub(r"\s+", "", inst.group(1)).upper()]
    signal = Signal(
        underlying=underlying,
        strike=int(inst.group(2)),
        option_type=inst.group(3).upper(),
        entry_trigger=_number(entry.group(1)),
        stoploss=_number(sl.group(1)),
        target=_number(target.group(1)) if target else None,
        raw_text=text,
    )

    # A long option trade needs SL below the entry trigger.
    if signal.stoploss <= 0 or signal.entry_trigger <= 0 or signal.stoploss >= signal.entry_trigger:
        return None
    # A target at or below the entry is meaningless for a long trade: ignore it, use the default.
    if signal.target is not None and signal.target <= signal.entry_trigger:
        signal = Signal(**{**signal.__dict__, "target": None})
    return signal


# "Risky Exit Now @ 160", "Risky Exit Now @160", "Exit now", "Nifty 25650CE Risky exit now @ 160".
# The line has to START with it (after an optional call name), so "don't exit now" or "risky exit done" don't match.
_EXIT_RE = re.compile(
    r"^[^\w\n]*(?:(?:bank\s*nifty|fin\s*nifty|midcp\s*nifty|nifty|sensex|bankex)\s*-?\s*\d{3,6}\s*(?:ce|pe)\b[^\w\n]*)?"
    r"(?:(?:risky\s+)?exit\s*now\b|risky\s+exit\b(?=\s*(?:@|at\b)))"
    r"(?:\s*(?:@|at|:|-)?\s*" + _NUM + r")?",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class ExitCall:
    price: float | None         # price in the message, used to tell which call is meant
    key: str | None             # the call, if the message names it


def parse_exit(text: str | None) -> ExitCall | None:
    """An instruction from the channel to get out of the running call now."""
    m = _EXIT_RE.search(text or "")
    if not m:
        return None
    named = _INSTRUMENT_RE.search(text)
    key = None
    if named:
        underlying = _UNDERLYINGS[re.sub(r"\s+", "", named.group(1)).upper()]
        key = f"{underlying}{int(named.group(2))}{named.group(3).upper()}"
    return ExitCall(price=float(m.group(1).replace(",", "")) if m.group(1) else None, key=key)
