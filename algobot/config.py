"""Settings loaded from .env / environment variables.

Every trading knob from the spec lives here so nothing is hard-coded elsewhere.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# India has no daylight saving, so a fixed offset is exact and avoids needing
# the `tzdata` package on Windows.
IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")

# Tick size used only in offline paper mode (no instrument list available).
EXCHANGE_FOR_DEFAULT_TICK = 0.05


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def _get(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _bool(name: str, default: bool) -> bool:
    value = _get(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on", "y"}


def _float(name: str, default: float) -> float:
    value = _get(name)
    return default if value is None else float(value)


def _int(name: str, default: int) -> int:
    value = _get(name)
    return default if value is None else int(value)


def _time(name: str, default: str) -> dt.time:
    value = _get(name, default)
    hour, minute = value.split(":")[:2]
    return dt.time(int(hour), int(minute))


def _choice(name: str, default: str, allowed: set[str]) -> str:
    value = (_get(name, default) or default).lower()
    if value not in allowed:
        raise ValueError(f"{name}={value!r} is invalid; use one of: {', '.join(sorted(allowed))}")
    return value


def _above_trigger_action() -> str:
    value = _choice("ABOVE_TRIGGER_ACTION", "market", {"market", "skip", "chase"})
    return "market" if value == "chase" else value  # "chase" was the old name


@dataclass
class Settings:
    # Mode
    trade_mode: str  # paper | live

    # Kite
    kite_api_key: str | None
    kite_api_secret: str | None
    kite_access_token: str | None
    kite_token_source: str      # env | ssm
    kite_token_param: str
    aws_region: str
    login_reminder_at: dt.time
    login_give_up_at: dt.time

    # Telegram
    telegram_mode: str  # user | bot
    telegram_api_id: int | None
    telegram_api_hash: str | None
    telegram_phone: str | None
    telegram_session: str
    telegram_bot_token: str | None
    telegram_chats: list[str]

    # Trading parameters
    lots_per_trade: int
    order_product: str
    entry_limit_buffer: float
    target_points: float
    sl_limit_buffer: float
    entry_cancel_time: dt.time
    market_open: dt.time
    market_close: dt.time
    allow_duplicate_signals: bool
    outside_hours_action: str  # ignore | queue
    above_trigger_action: str  # market | skip
    max_chase_points: float    # 0 = no limit
    market_entry_buffer: float
    market_entry_timeout_seconds: int
    partial_fill_wait_seconds: int
    exit_fill_timeout_seconds: int
    sl_trigger_offset: float
    exit_chase_after_seconds: float
    exit_chase_interval_seconds: float
    exit_chase_max_tries: int
    exit_chase_offset: float
    alerts_enabled: bool
    alert_chat: str | None
    max_qty_per_order: int | None
    max_lots_per_order: int            # exchange freeze limit in lots; bigger calls are split (0 = never split)
    poll_interval_seconds: float
    min_lots_per_trade: int = 1        # funds cover fewer lots than this: skip the call
    funds_reserve: float = 0.0         # rupees to always leave unused in the account
    entry_trigger_offset: float = 1.0  # "above 160" -> the buy triggers at 161
    avoid_on_message: bool = True      # "Avoid All": discard calls that aren't bought yet
    mistake_on_message: bool = True    # "Typing mistake": the next call replaces the previous one
    resume_in_channel: bool = True     # RESUME also works in the signal channel (anyone who can post there)
    exit_on_message: bool = True       # "Risky Exit Now @ 160" from the channel: sell at the current price
    exit_message_buffer: float = 2.0   # lowest price accepted = current price - this; fills at the best price
    track_premium: bool = True         # record how high each call goes before its SL (reads prices only)
    premium_track_seconds: float = 5.0
    paper_funds: float | None = None   # paper mode: simulated balance (None = unlimited)

    # Per-underlying overrides, e.g. {"SENSEX": {"target_points": 20.0}}; see for_underlying()
    overrides: dict = field(default_factory=dict)

    # Files
    db_file: Path = Path("data/algobot.db")
    state_file: Path = Path("data/trades.json")   # old JSON file, imported into the database once
    log_file: Path = Path("logs/algobot.log")

    def for_underlying(self, underlying: str | None) -> "Settings":
        """Settings with any <UNDERLYING>_<SETTING> overrides applied, e.g. SENSEX_TARGET_POINTS=20."""
        extra = self.overrides.get((underlying or "").upper())
        return dataclasses.replace(self, **extra) if extra else self

    @property
    def is_live(self) -> bool:
        return self.trade_mode == "live"

    def validate(self) -> list[str]:
        """Return a list of problems; empty list means OK."""
        problems = []
        for u, values in self.overrides.items():
            sub = dataclasses.replace(self, overrides={}, **values)
            problems += [f"{u}: {p}" for p in sub.validate() if any(k.upper() in p for k in values)]
        if self.max_lots_per_order < 0:
            problems.append("MAX_LOTS_PER_ORDER cannot be negative")
        if self.lots_per_trade < 1:
            problems.append("LOTS_PER_TRADE must be at least 1")
        if not 1 <= self.min_lots_per_trade <= max(1, self.lots_per_trade):
            problems.append("MIN_LOTS_PER_TRADE must be between 1 and LOTS_PER_TRADE")
        if self.exit_message_buffer < 0:
            problems.append("EXIT_MESSAGE_BUFFER cannot be negative")
        if self.premium_track_seconds < 1:
            problems.append("PREMIUM_TRACK_SECONDS must be at least 1")
        if self.funds_reserve < 0:
            problems.append("FUNDS_RESERVE cannot be negative")
        if self.entry_trigger_offset < 0:
            problems.append("ENTRY_TRIGGER_OFFSET cannot be negative")
        if self.entry_limit_buffer <= 0:
            problems.append("ENTRY_LIMIT_BUFFER must be greater than 0")
        if self.sl_trigger_offset < 0:
            problems.append("SL_TRIGGER_OFFSET cannot be negative")
        if self.exit_chase_offset < 0:
            problems.append("EXIT_CHASE_OFFSET cannot be negative")
        if self.market_entry_buffer <= 0:
            problems.append("MARKET_ENTRY_BUFFER must be greater than 0")
        if self.sl_limit_buffer <= 0:
            problems.append("SL_LIMIT_BUFFER must be greater than 0")
        if self.target_points <= 0:
            problems.append("TARGET_POINTS must be greater than 0")
        if self.order_product not in {"NRML", "MIS"}:
            problems.append("ORDER_PRODUCT must be NRML or MIS")
        if self.is_live and self.order_product != "NRML":
            problems.append(
                "Live mode needs ORDER_PRODUCT=NRML: the exit GTT is placed as NRML, and an NRML "
                "SELL against an MIS buy would open a new short position instead of closing it"
            )
        if not self.telegram_chats:
            problems.append("TELEGRAM_CHANNEL_ID is empty (set the @username or numeric ID of the signal chat)")
        if self.telegram_mode == "user" and (not self.telegram_api_id or not self.telegram_api_hash):
            problems.append("TELEGRAM_MODE=user needs TELEGRAM_API_ID and TELEGRAM_API_HASH (from my.telegram.org)")
        if self.telegram_mode == "bot" and not self.telegram_bot_token:
            problems.append("TELEGRAM_MODE=bot needs TELEGRAM_BOT_TOKEN")
        if self.is_live:
            if not self.kite_api_key:
                problems.append("KITE_API_KEY is missing")
            if not self.kite_access_token and self.kite_token_source == "env":
                problems.append("KITE_ACCESS_TOKEN is missing - run: python generate_kite_token.py")
        if self.entry_cancel_time <= self.market_open:
            problems.append("ENTRY_CANCEL_TIME must be after market open")
        return problems


# Settings that can be set per underlying: SENSEX_TARGET_POINTS=20, NIFTY_LOTS_PER_TRADE=2, ...
PER_UNDERLYING = {
    "lots_per_trade": int, "entry_trigger_offset": float, "entry_limit_buffer": float, "target_points": float, "sl_trigger_offset": float,
    "sl_limit_buffer": float, "max_chase_points": float, "market_entry_buffer": float,
    "market_entry_timeout_seconds": int, "exit_chase_offset": float, "max_qty_per_order": int,
    "max_lots_per_order": int, "min_lots_per_trade": int,
}
# Exchange freeze limits (max lots in one order). Override with e.g. NIFTY_MAX_LOTS_PER_ORDER=27.
DEFAULT_OVERRIDES = {"NIFTY": {"max_lots_per_order": 27}, "SENSEX": {"max_lots_per_order": 50}}
UNDERLYINGS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")


def _load_overrides() -> dict:
    out: dict = {u: dict(v) for u, v in DEFAULT_OVERRIDES.items()}
    for u in UNDERLYINGS:
        for name, cast in PER_UNDERLYING.items():
            value = _get(f"{u}_{name.upper()}")
            if value is not None:
                out.setdefault(u, {})[name] = cast(value)
    return out


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)

    api_id = _get("TELEGRAM_API_ID")
    chats_raw = _get("TELEGRAM_CHANNEL_ID", "") or ""
    max_qty = _get("MAX_QTY_PER_ORDER")

    # Older .env files used PLACE_MODE; keep accepting it.
    mode = _get("TRADE_MODE") or _get("PLACE_MODE") or "paper"
    mode = "paper" if mode.lower() == "demo" else mode.lower()
    if mode not in {"paper", "live"}:
        raise ValueError("TRADE_MODE must be paper or live")

    return Settings(
        trade_mode=mode,
        kite_api_key=_get("KITE_API_KEY"),
        kite_api_secret=_get("KITE_API_SECRET"),
        kite_access_token=_get("KITE_ACCESS_TOKEN"),
        kite_token_source=_choice("KITE_TOKEN_SOURCE", "env", {"env", "ssm"}),
        kite_token_param=_get("KITE_TOKEN_PARAM", "/algobot/kite_access_token"),
        aws_region=_get("AWS_REGION", "ap-south-1"),
        login_reminder_at=_time("LOGIN_REMINDER_AT", "09:05"),
        login_give_up_at=_time("LOGIN_GIVE_UP_AT", "15:00"),
        telegram_mode=_choice("TELEGRAM_MODE", "user", {"user", "bot"}),
        telegram_api_id=int(api_id) if api_id else None,
        telegram_api_hash=_get("TELEGRAM_API_HASH"),
        telegram_phone=_get("TELEGRAM_PHONE"),
        telegram_session=_get("TELEGRAM_SESSION", str(PROJECT_ROOT / "trading_bot_session")),
        telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
        telegram_chats=[c.strip() for c in chats_raw.split(",") if c.strip()],
        lots_per_trade=_int("LOTS_PER_TRADE", 1),
        order_product=(_get("ORDER_PRODUCT", "NRML") or "NRML").upper(),
        entry_limit_buffer=_float("ENTRY_LIMIT_BUFFER", 1.0),
        target_points=_float("TARGET_POINTS", 10.0),
        sl_limit_buffer=_float("SL_LIMIT_BUFFER", 2.0),
        entry_cancel_time=_time("ENTRY_CANCEL_TIME", "15:15"),
        market_open=_time("MARKET_OPEN", "09:15"),
        market_close=_time("MARKET_CLOSE", "15:30"),
        allow_duplicate_signals=_bool("ALLOW_DUPLICATE_SIGNALS", False),
        outside_hours_action=_choice("OUTSIDE_HOURS_ACTION", "ignore", {"ignore", "queue"}),
        above_trigger_action=_above_trigger_action(),
        max_chase_points=_float("MAX_CHASE_POINTS", 10.0),
        market_entry_buffer=_float("MARKET_ENTRY_BUFFER", 2.0),
        market_entry_timeout_seconds=_int("MARKET_ENTRY_TIMEOUT_SECONDS", 20),
        partial_fill_wait_seconds=_int("PARTIAL_FILL_WAIT_SECONDS", 60),
        exit_fill_timeout_seconds=_int("EXIT_FILL_TIMEOUT_SECONDS", 60),
        sl_trigger_offset=_float("SL_TRIGGER_OFFSET", 1.0),
        exit_chase_after_seconds=_float("EXIT_CHASE_AFTER_SECONDS", 5),
        exit_chase_interval_seconds=_float("EXIT_CHASE_INTERVAL_SECONDS", 3),
        exit_chase_max_tries=_int("EXIT_CHASE_MAX_TRIES", 10),
        exit_chase_offset=_float("EXIT_CHASE_OFFSET", 1.0),
        alerts_enabled=_bool("TELEGRAM_ALERTS", True),
        alert_chat=_get("TELEGRAM_ALERT_CHAT"),
        max_qty_per_order=int(max_qty) if max_qty else None,
        max_lots_per_order=_int("MAX_LOTS_PER_ORDER", 0),
        poll_interval_seconds=_float("POLL_INTERVAL_SECONDS", 2.0),
        min_lots_per_trade=_int("MIN_LOTS_PER_TRADE", 1),
        funds_reserve=_float("FUNDS_RESERVE", 0.0),
        entry_trigger_offset=_float("ENTRY_TRIGGER_OFFSET", 1.0),
        avoid_on_message=_bool("AVOID_ON_MESSAGE", True),
        mistake_on_message=_bool("MISTAKE_ON_MESSAGE", True),
        resume_in_channel=_bool("RESUME_IN_CHANNEL", True),
        exit_on_message=_bool("EXIT_ON_MESSAGE", True),
        exit_message_buffer=_float("EXIT_MESSAGE_BUFFER", 2.0),
        track_premium=_bool("TRACK_PREMIUM", True),
        premium_track_seconds=_float("PREMIUM_TRACK_SECONDS", 5.0),
        paper_funds=_float("PAPER_FUNDS", 0.0) or None,
        overrides=_load_overrides(),
        db_file=Path(_get("DB_FILE", str(PROJECT_ROOT / "data" / "algobot.db"))),
        state_file=Path(_get("STATE_FILE", str(PROJECT_ROOT / "data" / "trades.json"))),
        log_file=Path(_get("LOG_FILE", str(PROJECT_ROOT / "logs" / "algobot.log"))),
    )
