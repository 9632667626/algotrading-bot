"""Telegram signal -> Zerodha Kite order bot.

    python run_bot.py                 # mode from TRADE_MODE in .env (default: paper)
    python run_bot.py --paper         # force paper trading
    python run_bot.py --live          # real orders (asks for confirmation)
    python run_bot.py --parse "Nifty 23500PE Good Above @ 180 Sl : 160"
    python run_bot.py --status        # today's trades
    python run_bot.py --report        # P&L and statistics, last 30 days (--report 7 for a week)
    python run_bot.py --trade <id>    # full timeline of one trade
    python run_bot.py --telegram-login  # one-time Telegram login on a new machine

All signals, trades and actions are stored in data/algobot.db (SQLite).

Kite login each day:
  * on your PC (KITE_TOKEN_SOURCE=env): python generate_kite_token.py before starting
  * on AWS (KITE_TOKEN_SOURCE=ssm): the bot sends you the Kite login link on Telegram;
    tap it, log in, and the bot starts trading by itself
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from algobot.brokers import BrokerError, KiteBroker, PaperBroker
from algobot.config import load_settings
from algobot.db import Database, EventRepository, PremiumRepository, Reports, SignalRepository, TradeRepository
from algobot.instruments import InstrumentResolver
from algobot.kite_token import TokenProvider, kite_login_url
from algobot.config import now_ist
from algobot.premium_tracker import PremiumTracker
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


def single_instance_lock(settings=None):
    """Stop two copies of the bot running at once.

    Windows: also blocks the old src/main.py bot (holds its mutex too).
    Linux/AWS: an exclusive lock on data/algobot.lock, released automatically if the process dies.
    """
    if os.name != "nt":
        import fcntl
        lock_path = (settings.db_file.parent if settings else __import__("pathlib").Path("data")) / "algobot.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return None
        handle.write(str(os.getpid()))
        handle.flush()
        return handle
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


def build_broker(settings, token: str | None):
    """Live: KiteBroker. Paper: PaperBroker, with real prices if the Kite token works."""
    if settings.is_live:
        broker = KiteBroker(settings, token)
        user = broker.check_session()
        logger.info("Kite session OK (user %s)", user)
        return broker, InstrumentResolver(broker.instruments)

    market = None
    if settings.kite_api_key and token:
        try:
            market = KiteBroker(settings, token)
            market.check_session()
            logger.info("Paper mode with LIVE Kite prices (no orders are sent to Kite)")
        except BrokerError as exc:
            logger.warning("Paper mode WITHOUT live prices (%s). Entries fill at the trigger instantly.", exc)
            market = None
    else:
        logger.warning("Paper mode WITHOUT live prices (no Kite token). Entries fill at the trigger instantly.")
    broker = PaperBroker(market, funds=settings.paper_funds)
    return broker, (InstrumentResolver(market.instruments) if market else None)


def _token_works(settings, token: str) -> bool:
    try:
        KiteBroker(settings, token).check_session()
        return True
    except BrokerError as exc:
        logger.warning("%s", exc)
        return False


async def obtain_token(settings, notify, provider: TokenProvider | None = None,
                       poll_seconds: float = 10.0) -> str | None:
    """Today's working Kite token, waiting for the phone login if needed.

    Returns None if there is no token and the bot should not trade today (it has told you why).
    """
    provider = provider or TokenProvider(settings)
    token = await asyncio.to_thread(provider.current)
    if token and await asyncio.to_thread(_token_works, settings, token):
        return token

    if provider.source == "env":
        if settings.is_live:
            raise BrokerError("Kite access token missing or expired - run: python generate_kite_token.py")
        return None  # paper mode can run without prices

    link = kite_login_url(settings.kite_api_key)
    logger.info("Waiting for today's Kite login: %s", link)
    await notify(f"🔑 Good morning! Tap to log in to Kite so the bot can trade today:\n{link}")
    reminded = False
    while True:
        await asyncio.sleep(poll_seconds)
        token = await asyncio.to_thread(provider.current)
        if token and await asyncio.to_thread(_token_works, settings, token):
            logger.info("Kite login received")
            return token
        now = now_ist().time()
        if not reminded and now >= settings.login_reminder_at:
            reminded = True
            await notify(f"⏰ Reminder: Kite login still pending - the bot is NOT trading yet.\n{link}")
        if now >= settings.login_give_up_at:
            await notify("❌ No Kite login today - the bot will not trade today.")
            return None


def open_database(settings):
    db = Database(settings.db_file)
    trades = TradeRepository(db)
    if settings.state_file.exists():
        trades.import_json(settings.state_file)
        trades = TradeRepository(db)
    return db, trades


async def run(settings) -> int:
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    if os.name != "nt":  # systemd stops the bot with SIGTERM: shut down cleanly
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, main_task.cancel)

    notifier = {"fn": None}
    ready = asyncio.Event()
    holder: dict = {}

    async def notify(text: str) -> None:
        logger.info("Alert: %s", text.replace("\n", " | "))
        if notifier["fn"]:
            await notifier["fn"](text)

    def set_notifier(fn):
        notifier["fn"] = fn
        if "manager" in holder:
            holder["manager"].notifier = fn

    async def on_message(text, ref, reply_ref=None):
        await ready.wait()            # messages that arrive during login are handled once trading starts
        await holder["manager"].handle_message(text, ref, reply_ref)

    async def on_command(text):       # STOP / RESUME, from your own Saved Messages
        await ready.wait()
        await holder["manager"].handle_command(text)

    # Telegram first, so the login link can be sent to you.
    listener = asyncio.create_task(run_listener(settings, on_message, set_notifier, on_command,
                                                lambda fn: holder.__setitem__("history", fn)))
    for _ in range(120):
        if notifier["fn"] or listener.done():
            break
        await asyncio.sleep(0.5)
    if listener.done():
        listener.result()  # raises the Telegram error

    db = manager = tracker = None
    try:
        token = await obtain_token(settings, notify)
        if token is None and settings.is_live:
            return 0
        broker, resolver = build_broker(settings, token)
        if resolver:
            await asyncio.to_thread(resolver.preload, ("NIFTY", "SENSEX"))
        db, trades = open_database(settings)
        logger.info("Database: %s", settings.db_file)
        manager = TradeManager(settings, broker, resolver, trades,
                               signals=SignalRepository(db, settings.trade_mode),
                               events=EventRepository(db, settings.trade_mode))
        manager.notifier = notifier["fn"]
        holder["manager"] = manager
        await manager.start()
        tracker = PremiumTracker(settings, broker, resolver, trades,
                                 PremiumRepository(db, settings.trade_mode), notify)
        tracker.start()
        logger.info("Bot ready | mode=%s | lots=%s | product=%s | target=+%s | entry buffer=%s | cutoff=%s",
                    settings.trade_mode.upper(), settings.lots_per_trade, settings.order_product,
                    settings.target_points, settings.entry_limit_buffer, settings.entry_cancel_time.strftime("%H:%M"))
        kite_state = "Kite OK" if token else "no Kite prices (paper dry-run)"
        if holder.get("history"):
            await manager.catch_up_commands(holder["history"])     # before any call is handled
        blocked = manager.stopped_by_user()
        await notify(f"✅ Bot running ({settings.trade_mode.upper()}) - {kite_state}, "
                     + ("but TRADING IS STOPPED. Send RESUME to take calls." if blocked else "listening for signals"))
        ready.set()
        await listener
    finally:
        if tracker is not None:
            await tracker.stop()
        if manager is not None:
            await manager.stop()
            summary = manager.summary()
            logger.info("Today's trades:\n%s", summary)
            try:
                await asyncio.wait_for(notify(f"🛑 Bot stopped. Today:\n{summary}"), timeout=10)
            except Exception:
                pass
        if not listener.done():
            listener.cancel()
            try:
                await listener
            except (asyncio.CancelledError, Exception):
                pass
        if db is not None:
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
    parser.add_argument("--telegram-login", action="store_true",
                        help="one-time Telegram login on a new machine (creates the session file)")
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

    if args.telegram_login:
        from algobot.telegram_source import telegram_login
        who = asyncio.run(telegram_login(settings))
        print(f"Telegram login OK as {who}. Session saved to {settings.telegram_session}.session")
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

    lock = single_instance_lock(settings)
    if lock is None:
        logger.error("Another copy of the bot (or the old src/main.py bot) is already running. Close it first.")
        return 1

    try:
        return asyncio.run(run(settings))
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Stopped")
        return 0
    except BrokerError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
