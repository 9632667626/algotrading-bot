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


# ---- exit messages. The wording varies ("Risky Exit Now @ 160", "Risky Exit", "Exit", "Risky"), so the
# keywords decide. What is NOT an instruction to get out now is filtered out by _NOT_NOW.
_KEYWORD_RE = re.compile(r"\b(?:exit|risk[ei]?y)\b", re.IGNORECASE)
_MENTION_RE = re.compile(r"\b(?:exit\w*|risk[ei]?y)\b", re.IGNORECASE)
_EXIT_WORD_RE = re.compile(r"\bexit\b", re.IGNORECASE)
# Unmistakable even when the message repeats the original call with its entry and SL.
_EXPLICIT_EXIT_RE = re.compile(r"\brisk[ei]?y\s+exit\b|\bexit\s*now\b", re.IGNORECASE)
_NOT_NOW = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:don'?t|do\s+not|not|never|avoid|without|no|no\s+need\s+(?:to|of|for))\s+(?:\w+\s+){0,2}exit\b",   # don't exit
    r"\bexit\s+(?:\w+\s+)?(?:done|given|hit|over|completed?|taken|was|plan|later|soon|if|when|once|only|above|below|not)\b",
    r"\b(?:already|took|taken|gave|will|would|shall|can|could|may|when|if|until|till|before|after|wait\w*)\s+(?:\w+\s+){0,3}exit\b",
    r"\bexit\b[^\n]*\?",                                                                                     # a question
)]
# "Risky" on its own often describes an entry ("risky trade, small qty"), not an exit.
_RISKY_ENTRY_RE = re.compile(r"\b(?:trades?|calls?|entry|buy|qty|quantity|lots?|market|zone|day|level)\b", re.IGNORECASE)
_EXIT_PRICE_RE = re.compile(r"\b(?:exit|risk[ei]?y)\b(?:\s*now\b)?\s*(?:@|at\b|:|-|around\b|near\b)*\s*" + _NUM
                            + r"(?!\s*(?:ce|pe|\d))", re.IGNORECASE)
_AT_PRICE_RE = re.compile(r"@\s*" + _NUM)
_HINT_UNDERLYING_RE = re.compile(r"\b(bank\s*nifty|fin\s*nifty|midcp\s*nifty|nifty|sensex|bankex)\b", re.IGNORECASE)
_HINT_STRIKE_RE = re.compile(r"\b(\d{4,6})\s*(?:ce|pe)\b", re.IGNORECASE)
_HINT_TYPE_RE = re.compile(r"(?:\b|\d)(ce|pe)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ExitCall:
    price: float | None = None          # anything the message says about which call is meant
    underlying: str | None = None
    strike: int | None = None
    option_type: str | None = None

    def fits(self, underlying: str, strike: int, option_type: str) -> bool:
        return (self.underlying in (None, underlying) and self.strike in (None, strike)
                and self.option_type in (None, option_type))


def parse_exit(text: str | None) -> ExitCall | None:
    """An instruction from the channel to get out of the running call now."""
    text = (text or "").replace("\u2019", "'")
    if not _KEYWORD_RE.search(text) or any(p.search(text) for p in _NOT_NOW):
        return None
    if not _EXPLICIT_EXIT_RE.search(text):
        if parse_signal(text) is not None:
            return None                                  # a new call that happens to say "risky" or "exit"
        # The channel heads new calls with "Small Qty ! Risky": without the word "exit" that is an entry,
        # also when it is sent on its own or the rest of the call can't be read.
        if not _EXIT_WORD_RE.search(text) and (_RISKY_ENTRY_RE.search(text) or _HINT_STRIKE_RE.search(text)):
            return None
    price = _EXIT_PRICE_RE.search(text) or _AT_PRICE_RE.search(text)
    name, strike, kind = _HINT_UNDERLYING_RE.search(text), _HINT_STRIKE_RE.search(text), _HINT_TYPE_RE.search(text)
    return ExitCall(
        price=float(price.group(1).replace(",", "")) if price else None,
        underlying=_UNDERLYINGS[re.sub(r"\s+", "", name.group(1)).upper()] if name else None,
        strike=int(strike.group(1)) if strike else None,
        option_type=kind.group(1).upper() if kind else None,
    )


def mentions_exit(text: str | None) -> bool:
    """Says something about exiting or risk, but isn't an instruction to sell now and isn't a new call."""
    return bool(_MENTION_RE.search(text or "")) and parse_exit(text) is None and parse_signal(text) is None


# ---- "Avoid", "Avoid All", "Avoid Sensex", "Nifty avoid", "Avoid CE": discard calls posted before it
_AVOID_WORD = r"\b(?:avoid|avoide|aviod|avod|ignore)\b"
_NAME = r"(?:bank\s*nifty|fin\s*nifty|midcp\s*nifty|nifty|sensex|bankex|\d{4,6}\s*(?:ce|pe)|\d{4,6}|ce|pe)\b"
_FILLER = r"(?:and|&|,|/|-|:|!|the|all|both|calls?|trades?|these|this|that|above|previous|last|for|today|now|please|pls)"
_NAMES_AFTER = re.compile(_AVOID_WORD + r"((?:\s*(?:" + _NAME + "|" + _FILLER + r"))*)", re.IGNORECASE)
_NAMES_BEFORE = re.compile(r"((?:(?:" + _NAME + "|" + _FILLER + r")\s*)*)" + _AVOID_WORD, re.IGNORECASE)
# Advice, not a command about a call: "avoid big quantity", "avoid overtrading", "don't avoid", "avoid exit"
_NOT_AVOID_RE = re.compile(
    _AVOID_WORD + r"[ \t]+(?:\w+[ \t]+){0,2}?(?:qty|quantity|lots?|loss(?:es)?|over\w*|greed\w*|revenge|rumou?rs?|panic|exit|mistakes|"
    r"averag\w*|news|noise|sl|stop\w*|targets?|risk|trading|hero|fomo)\b|\b(?:don'?t|do\s+not|not|never|no\s+need\s+to)\s+" + _AVOID_WORD
    + r"|" + _AVOID_WORD + r"[^\n]*\?|" + _AVOID_WORD + r"[ \t]+(?:(?:if|when|once)\b|(?:above|below)[ \t]+@?[ \t]*\d)", re.IGNORECASE)


@dataclass(frozen=True)
class AvoidCall:
    """Which calls to discard. Empty sets = every call posted before."""
    underlyings: frozenset = frozenset()
    strikes: frozenset = frozenset()
    option_types: frozenset = frozenset()

    def fits(self, underlying: str, strike: int, option_type: str) -> bool:
        return ((not self.underlyings or underlying in self.underlyings)
                and (not self.strikes or strike in self.strikes)
                and (not self.option_types or option_type in self.option_types))

    @property
    def names(self) -> str:
        parts = sorted(self.underlyings) + [str(x) for x in sorted(self.strikes)] + sorted(self.option_types)
        return " ".join(parts) or "all"


def parse_avoid(text: str | None) -> AvoidCall | None:
    text = (text or "").replace("\u2019", "'")
    if not re.search(_AVOID_WORD, text, re.IGNORECASE) or _NOT_AVOID_RE.search(text):
        return None
    # Only names next to the word count: "Avoid Nifty, hold Sensex" is about Nifty.
    near = " ".join(m.group(1) for r in (_NAMES_AFTER, _NAMES_BEFORE) for m in r.finditer(text))
    return AvoidCall(
        underlyings=frozenset(_UNDERLYINGS[re.sub(r"\s+", "", n).upper()] for n in _HINT_UNDERLYING_RE.findall(near)),
        strikes=frozenset(int(n) for n in re.findall(r"\b(\d{4,6})(?=\s*(?:ce|pe)?\b)", near, re.IGNORECASE)),
        option_types=frozenset(n.upper() for n in _HINT_TYPE_RE.findall(near)),
    )


# ---- "Typing mistake" / "Mistake": the previous call was wrong, the next call replaces it
_TYPING_MISTAKE_RE = re.compile(r"\b(?:typing|type|typed|typo\w*|spelling)\s*(?:mistake?s?|mistak\w*|error)\b|\btypo\b", re.IGNORECASE)
_MISTAKE_RE = re.compile(r"\b(?:mistake|mistak|mistaken|mistakenly)\b", re.IGNORECASE)
_NOT_MISTAKE_RE = re.compile(
    r"\b(?:no|not\s+a|don'?t|do\s+not|never|avoid|biggest|big|common|same|repeat|learn\w*|your|my|every|any)\s+(?:\w+\s+){0,3}mistake\b"
    r"|\bmistake\b[^\n]*\?", re.IGNORECASE)


def parse_mistake(text: str | None) -> bool:
    text = (text or "").replace("\u2019", "'")
    if re.search(r"\bno\s+typing\s+mistake\b", text, re.IGNORECASE):
        return False
    if _TYPING_MISTAKE_RE.search(text):
        return True
    # A lone "mistake" counts in a short message (or together with the corrected call), not in long advice.
    return bool(_MISTAKE_RE.search(text)) and not _NOT_MISTAKE_RE.search(text) \
        and (len(text.split()) <= 8 or parse_signal(text) is not None)


# ---- commands: the WHOLE message must be the command, so "SL hit, stop" or "market may resume" do nothing
_STOP_RE = re.compile(r"(?:(?:please|pls)\s+)?stop(?:\s+(?:the|bot|trad(?:e|es|ing)|now|for|today|day))*\s*[.!]*", re.IGNORECASE)
_RESUME_RE = re.compile(r"resume\s*[.!]*", re.IGNORECASE)


def parse_command(text: str | None) -> str | None:
    """"STOP" (also "stop trading", "stop the bot") or "RESUME"."""
    text = (text or "").strip()
    return "STOP" if _STOP_RE.fullmatch(text) else "RESUME" if _RESUME_RE.fullmatch(text) else None
