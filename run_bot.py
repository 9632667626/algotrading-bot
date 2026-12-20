"""Telegram signal -> Zerodha Kite order bot.

    python run_bot.py                 # mode from TRADE_MODE in .env (default: paper)
    python run_bot.py --paper         # force paper trading
    python run_bot.py --live          # real orders (asks for confirmation)
    python run_bot.py --parse "Nifty 23500PE Good Above @ 180 Sl : 160"
    python run_bot.py --status        # today's trades
    python run_bot.py --report        # P&L and statistics, last 30 days (--report 7 for a week)
    python run_bot.py --trade <id>    # full timeline of one trade

All signals, trades and actions are stored in data/algobot.db (SQLite).

Every morning before market open:  python generate_kite_token.py
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from algobot.brokers import BrokerError, KiteBroker, PaperBroker
from algobot.config import load_settings
from algobot.db import Database, EventRepository, Reports, SignalRepository, TradeRepository
from algobot.instruments import InstrumentResolver
from algobot.signal_parser import parse_signal
from algobot.telegram_source import run_listener
from algobot.trade_manager import TradeManager

CONFIRM_TEXT = "YES_I_ACCEPT_REAL_ORDERS"
logger = logging.getLogger("algobot")


def setup_logging(log_file) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
        force=True,
    )
    for noisy in ("httpx", "httpcore", "telethon", "urllib3", "telegram"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def single_instance_lock():
    """Stop two copies of the bot - or this bot and the old src/main.py - running at once (Windows).

    Holds both the new lock and the one the old bot uses, so whichever starts second refuses to run.
    """
    if os.name != "nt":
        return True
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handles = []
    for name in ("Global\\AlgoBotSingleInstance", "Global\\AlgoTradingBotSingleInstance"):
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle or ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return None
        handles.append(handle)
    return handles


def confirm_live() -> bool:
    if os.getenv("LIVE_TRADING_CONFIRM", "").strip() == CONFIRM_TEXT:
        return True
    if sys.stdin and sys.stdin.isatty():
        answer = input(f"LIVE mode places REAL orders. Type {CONFIRM_TEXT} to continue: ").strip()
        return answer == CONFIRM_TEXT
    return False


def build_broker(settings):
    """Live: KiteBroker. Paper: PaperBroker, with real prices if the Kite token works."""
    if settings.is_live:
        broker = KiteBroker(settings)
        user = broker.check_session()
        logger.info("Kite session OK (user %s)", user)
        return broker, InstrumentResolver(broker.instruments)

    market = None
    if settings.kite_api_key and settings.kite_access_token:
        try:
            market = KiteBroker(settings)
            market.check_session()
            logger.info("Paper mode with LIVE Kite prices (no orders are sent to Kite)")
        except BrokerError as exc:
            logger.warning("Paper mode WITHOUT live prices (%s). Entries fill at the trigger instantly.", exc)
            market = None
    else:
        logger.warning("Paper mode WITHOUT live prices (no Kite token). Entries fill at the trigger instantly.")
    broker = PaperBroker(market)
    return broker, (InstrumentResolver(market.instruments) if market else None)


def open_database(settings):
    db = Database(settings.db_file)
    trades = TradeRepository(db)
    if settings.state_file.exists():
        trades.import_json(settings.state_file)
        trades = TradeRepository(db)
    return db, trades


async def run(settings) -> int:
    broker, resolver = build_broker(settings)
    if resolver:
        await asyncio.to_thread(resolver.preload, ("NIFTY",))
    db, trades = open_database(settings)
    logger.info("Database: %s", settings.db_file)
    manager = TradeManager(settings, broker, resolver, trades,
                           signals=SignalRepository(db, settings.trade_mode),
                           events=EventRepository(db, settings.trade_mode))
    await manager.start()
    logger.info("Bot ready | mode=%s | lots=%s | product=%s | target=+%s | entry buffer=%s | cutoff=%s",
                settings.trade_mode.upper(), settings.lots_per_trade, settings.order_product,
                settings.target_points, settings.entry_limit_buffer, settings.entry_cancel_time.strftime("%H:%M"))
    try:
        def set_notifier(fn):
            manager.notifier = fn
        await run_listener(settings, manager.handle_message, set_notifier)
    finally:
        await manager.stop()
        logger.info("Today's trades:\n%s", manager.summary())
        db.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram -> Kite signal bot")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--paper", action="store_true", help="force paper trading")
    group.add_argument("--live", action="store_true", help="place real orders")
    parser.add_argument("--parse", metavar="TEXT", help="only parse a message and print the result")
    parser.add_argument("--status", action="store_true", help="show today's trades and exit")
    parser.add_argument("--report", nargs="?", const=30, type=int, metavar="DAYS",
                        help="P&L and statistics for the last DAYS days (default 30)")
    parser.add_argument("--trade", metavar="ID", help="show the full timeline of one trade")
    args = parser.parse_args()

    if args.parse is not None:
        print(parse_signal(args.parse.replace("\\n", "\n")))
        return 0

    if args.paper:
        os.environ["TRADE_MODE"] = "paper"
    if args.live:
        os.environ["TRADE_MODE"] = "live"
    settings = load_settings()
    setup_logging(settings.log_file)

    if args.status or args.report is not None or args.trade:
        db, trades = open_database(settings)
        if args.status:
            print(TradeManager(settings, PaperBroker(None), None, trades).summary())
        if args.report is not None:
            print(Reports(db, settings.trade_mode).text(args.report))
        if args.trade:
            trade = trades.get(args.trade)
            if trade is None:
                print(f"No trade {args.trade}")
            else:
                print(trade)
                for e in EventRepository(db, settings.trade_mode).for_trade(args.trade):
                    print(f"  {e['at']}  {e['event']:<22} {e['details'] or ''}")
        db.close()
        return 0

    problems = settings.validate()
    if problems:
        for p in problems:
            logger.error("Config: %s", p)
        return 2

    if settings.is_live and not confirm_live():
        logger.error("Live trading not confirmed. Set LIVE_TRADING_CONFIRM=%s in .env or type it at the prompt.",
                     CONFIRM_TEXT)
        return 2

    lock = single_instance_lock()
    if lock is None:
        logger.error("Another copy of the bot (or the old src/main.py bot) is already running. Close it first.")
        return 1

    try:
        return asyncio.run(run(settings))
    except KeyboardInterrupt:
        logger.info("Stopped by user")
        return 0
    except BrokerError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
