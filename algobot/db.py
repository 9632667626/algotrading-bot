"""SQLite storage: every Telegram signal, every trade, and every action taken.

    Database           - one connection to data/algobot.db, table creation/upgrades, transactions
    SignalRepository   - each Telegram message and what the bot decided about it
    TradeRepository    - one row per trade (same methods the old JSON store had)
    EventRepository    - timeline of actions: orders, fills, GTTs, chase steps, alerts
    PremiumRepository  - how high each call went before its SL, one readable row per call
    Reports            - P&L and statistics for --report

Only this module contains SQL. Moving to Postgres later means changing this file only.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
import typing
from contextlib import contextmanager
from pathlib import Path

from .config import now_ist
from .store import Status, Trade

logger = logging.getLogger(__name__)


def _now() -> str:
    return now_ist().isoformat(timespec="milliseconds")


# One row per call read from Telegram, bought or not. Times are IST; prices are option premiums in rupees.
PREMIUM_COLUMNS = {
    "day": "TEXT NOT NULL",            # 2026-12-22
    "call": "TEXT NOT NULL",           # NIFTY 25650 CE
    "call_time": "TEXT",               # when the message came
    "status": "TEXT NOT NULL",         # WAITING / TRACKING / SL_HIT / MARKET_CLOSE / ENTRY_NOT_REACHED /
                                       # INCOMPLETE (bot went off) / NOT_TRACKED (after market close)
    "summary": "TEXT",                 # the whole story in one sentence
    "bot_bought": "TEXT",              # YES / NO
    "not_bought_reason": "TEXT",
    "signal_entry": "REAL",            # entry, SL and target of the call
    "stoploss": "REAL",
    "target": "REAL",
    "start_price": "REAL",             # points are counted from here: the bot's buy price, or the entry if not bought
    "started_at": "TEXT",
    "target_hit": "TEXT",              # YES / NO
    "target_hit_at": "TEXT",
    "highest_premium": "REAL",         # highest price between the start and the SL / market close
    "highest_points": "REAL",          # highest_premium - start_price
    "highest_percent": "REAL",
    "highest_at": "TEXT",
    "ended_at": "TEXT",                # when the SL was hit, or market close
    "exit_price": "REAL",              # where the bot actually sold (bought calls only, as are the next 8)
    "exited_at": "TEXT",
    "exit_reason": "TEXT",
    "trade_points": "REAL",            # exit_price - start_price
    "trade_pnl": "REAL",
    "points_missed": "REAL",           # highest_premium - exit_price
    "rupees_missed": "REAL",           # points_missed x quantity
    "lots": "REAL",
    "quantity": "INTEGER",
    "note": "TEXT",
    "sl_trigger": "REAL",              # the bot's SL trigger; tracking ends when this is touched
    "last_premium": "REAL",
    "last_checked_at": "TEXT",
    "day_high_seen": "REAL",
    "day_low_seen": "REAL",
    "underlying": "TEXT",
    "strike": "INTEGER",
    "option_type": "TEXT",
    "tradingsymbol": "TEXT",
    "exchange": "TEXT",
    "instrument_token": "INTEGER",
    "lot_size": "INTEGER",
    "mode": "TEXT NOT NULL",           # live / paper
    "signal_ids": "TEXT",              # -> signals.id (several if the call was posted again)
    "call_id": "TEXT PRIMARY KEY",
}
PREMIUM_TABLE = "CREATE TABLE IF NOT EXISTS premium_tracking (" + ", ".join(
    f'"{k}" {v}' for k, v in PREMIUM_COLUMNS.items()) + ")"


# ----------------------------------------------------------------------------- database
class Database:
    SCHEMA_VERSION = 1

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.is_new = self.path == ":memory:" or not Path(self.path).exists()
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")      # safe on crash; readable while the bot runs
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    @contextmanager
    def transaction(self):
        """All writes inside happen together or not at all."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -- schema -------------------------------------------------------------------------
    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        with self.transaction() as c:
            if version < 1:
                c.execute("""
                    CREATE TABLE IF NOT EXISTS signals (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        received_at     TEXT NOT NULL,
                        mode            TEXT NOT NULL,
                        message_ref     TEXT,              -- "<chat_id>:<message_id>"
                        raw_text        TEXT,
                        parsed_ok       INTEGER NOT NULL DEFAULT 0,
                        underlying      TEXT,
                        strike          INTEGER,
                        option_type     TEXT,
                        entry           REAL,
                        stoploss        REAL,
                        target          REAL,
                        decision        TEXT,              -- TRADED / QUEUED / REPEAT_IGNORED / ...
                        decision_reason TEXT,
                        trade_id        TEXT,
                        UNIQUE (mode, message_ref)         -- one Telegram message = one decision
                    )""")
                c.execute("CREATE INDEX IF NOT EXISTS ix_signals_day ON signals(received_at)")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS trades (
                        id TEXT PRIMARY KEY
                    )""")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS events (
                        id        INTEGER PRIMARY KEY AUTOINCREMENT,
                        at        TEXT NOT NULL,
                        mode      TEXT NOT NULL,
                        trade_id  TEXT,
                        signal_id INTEGER,
                        event     TEXT NOT NULL,
                        details   TEXT
                    )""")
                c.execute("CREATE INDEX IF NOT EXISTS ix_events_trade ON events(trade_id)")
            c.execute(PREMIUM_TABLE)
            c.execute("""
                CREATE TABLE IF NOT EXISTS trading_switch (      -- STOP / RESUME commands, newest row = current state
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    at      TEXT NOT NULL,
                    mode    TEXT NOT NULL,
                    command TEXT NOT NULL,                       -- STOP / RESUME
                    source  TEXT
                )""")
            c.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
        self._sync_trade_columns()

    def _sync_trade_columns(self) -> None:
        """Add a column for every Trade field that the table doesn't have yet.

        New fields added to Trade later appear in the database automatically on startup,
        without losing existing rows.
        """
        existing = {r["name"] for r in self.query("PRAGMA table_info(trades)")}
        hints = typing.get_type_hints(Trade)
        with self.transaction() as c:
            for f in dataclasses.fields(Trade):
                if f.name in existing:
                    continue
                c.execute(f'ALTER TABLE trades ADD COLUMN "{f.name}" {_sql_type(hints[f.name])}')
            c.execute("CREATE INDEX IF NOT EXISTS ix_trades_status ON trades(mode, status)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_trades_key ON trades(mode, signal_key)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_trades_day ON trades(created_at)")


def _sql_type(hint) -> str:
    args = typing.get_args(hint) or (hint,)
    if bool in args:
        return "INTEGER"
    if int in args:
        return "INTEGER"
    if float in args:
        return "REAL"
    return "TEXT"


# ----------------------------------------------------------------------------- signals
class SignalRepository:
    def __init__(self, db: Database, mode: str):
        self.db = db
        self.mode = mode

    def record_received(self, raw_text: str, message_ref: str | None) -> int | None:
        """Save a message BEFORE processing it. Returns its id, or None if this exact
        Telegram message was already recorded (duplicate delivery / replay after restart)."""
        try:
            with self.db.transaction() as c:
                cur = c.execute(
                    "INSERT INTO signals (received_at, mode, message_ref, raw_text) VALUES (?, ?, ?, ?)",
                    (_now(), self.mode, None if message_ref is None else str(message_ref), raw_text),
                )
                return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def record_parsed(self, signal_id: int, signal) -> None:
        with self.db.transaction() as c:
            c.execute(
                """UPDATE signals SET parsed_ok=1, underlying=?, strike=?, option_type=?, entry=?, stoploss=?, target=?
                   WHERE id=?""",
                (signal.underlying, signal.strike, signal.option_type, signal.entry_trigger, signal.stoploss,
                 signal.target, signal_id),
            )

    def record_decision(self, signal_id: int | None, decision: str, reason: str | None = None,
                        trade_id: str | None = None) -> None:
        if signal_id is None:
            return
        with self.db.transaction() as c:
            c.execute("UPDATE signals SET decision=?, decision_reason=?, trade_id=COALESCE(?, trade_id) WHERE id=?",
                      (decision, reason, trade_id, signal_id))

    def previous_call(self, before_id: int, chat: str | None) -> sqlite3.Row | None:
        """Today's latest call posted before this message (in the same chat)."""
        rows = self.db.query("""SELECT *, underlying || strike || option_type AS key FROM signals WHERE mode=? AND parsed_ok=1
                                AND id < ? AND substr(received_at, 1, 10)=? ORDER BY id DESC""",
                             (self.mode, before_id, _now()[:10]))
        return next((r for r in rows if chat is None or (r["message_ref"] or "").startswith(chat + ":")), None)

    def key_of_message(self, message_ref: str) -> str | None:
        """The call (e.g. NIFTY25650CE) that a Telegram message was about."""
        rows = self.db.query("""SELECT underlying || strike || option_type AS k FROM signals
                                WHERE mode=? AND message_ref=? AND parsed_ok=1""", (self.mode, message_ref))
        return rows[0]["k"] if rows else None

    def get(self, signal_id: int) -> sqlite3.Row | None:
        rows = self.db.query("SELECT * FROM signals WHERE id=?", (signal_id,))
        return rows[0] if rows else None


# ----------------------------------------------------------------------------- trades
class TradeRepository:
    """Same interface as the old JSON TradeStore: .trades, save(), active(), active_for_key().

    `.trades` is an in-memory cache of running trades plus the last few days, so the
    trading loop never waits on a query. Every save() writes through to SQLite first.
    """

    CACHE_DAYS = 7

    def __init__(self, db: Database):
        self.db = db
        self._fields = [f.name for f in dataclasses.fields(Trade)]
        self.trades: dict[str, Trade] = {}
        since = (now_ist().date().toordinal() - self.CACHE_DAYS)
        import datetime as _dt
        since_iso = _dt.date.fromordinal(since).isoformat()
        active = tuple(Status.ACTIVE)
        rows = self.db.query(
            f"SELECT * FROM trades WHERE created_at >= ? OR status IN ({','.join('?' * len(active))})",
            (since_iso, *active),
        )
        for row in rows:
            trade = self._from_row(row)
            self.trades[trade.id] = trade

    def _from_row(self, row: sqlite3.Row) -> Trade:
        data = {k: row[k] for k in row.keys() if k in self._fields}
        data["market_entry"] = bool(data.get("market_entry"))
        if data.get("telegram_message_id") is not None:
            data["telegram_message_id"] = str(data["telegram_message_id"])
        return Trade(**data)

    def save(self, trade: Trade | None = None) -> None:
        if trade is None:
            return
        trade.updated_at = now_ist().isoformat(timespec="seconds")
        values = dataclasses.asdict(trade)
        values["market_entry"] = int(bool(values["market_entry"]))
        cols = ", ".join(f'"{c}"' for c in self._fields)
        marks = ", ".join("?" for _ in self._fields)
        updates = ", ".join(f'"{c}"=excluded."{c}"' for c in self._fields if c != "id")
        with self.db.transaction() as c:
            c.execute(f"INSERT INTO trades ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
                      [values[f] for f in self._fields])
        self.trades[trade.id] = trade

    def active(self) -> list[Trade]:
        return [t for t in self.trades.values() if t.status in Status.ACTIVE]

    def active_for_key(self, key: str, mode: str) -> list[Trade]:
        """Trades for this strike/type that are still running (any day - an NRML position can carry over)."""
        return [t for t in self.trades.values()
                if t.signal_key == key and t.mode == mode and t.status in Status.ACTIVE]

    def get(self, trade_id: str) -> Trade | None:
        if trade_id in self.trades:
            return self.trades[trade_id]
        rows = self.db.query("SELECT * FROM trades WHERE id=?", (trade_id,))
        return self._from_row(rows[0]) if rows else None

    def import_json(self, json_path: Path) -> int:
        """One-time import of the old data/trades.json."""
        json_path = Path(json_path)
        if not json_path.exists():
            return 0
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        count = 0
        for item in raw:
            data = {k: v for k, v in item.items() if k in self._fields}
            if data.get("telegram_message_id") is not None:
                data["telegram_message_id"] = str(data["telegram_message_id"])
            trade = Trade(**data)
            updated = trade.updated_at
            self.save(trade)
            trade.updated_at = updated
            count += 1
        json_path.replace(json_path.with_suffix(".imported.json"))
        logger.info("Imported %d trade(s) from %s into the database", count, json_path)
        return count


# ----------------------------------------------------------------------------- events
class EventRepository:
    def __init__(self, db: Database, mode: str):
        self.db = db
        self.mode = mode

    def log(self, event: str, trade_id: str | None = None, signal_id: int | None = None, **details) -> None:
        try:
            with self.db.transaction() as c:
                c.execute(
                    "INSERT INTO events (at, mode, trade_id, signal_id, event, details) VALUES (?, ?, ?, ?, ?, ?)",
                    (_now(), self.mode, trade_id, signal_id, event,
                     json.dumps(details, default=str) if details else None),
                )
        except Exception:
            # The audit trail must never stop trading.
            logger.warning("Could not write event %s", event, exc_info=True)

    def for_trade(self, trade_id: str) -> list[sqlite3.Row]:
        return self.db.query("SELECT * FROM events WHERE trade_id=? ORDER BY id", (trade_id,))


# ----------------------------------------------------------------------------- premium tracking
class PremiumRepository:
    def __init__(self, db: Database, mode: str):
        self.db = db
        self.mode = mode

    @staticmethod
    def blank() -> dict:
        return dict.fromkeys(PREMIUM_COLUMNS)

    def save(self, row: dict) -> None:
        cols = list(PREMIUM_COLUMNS)
        with self.db.transaction() as c:
            c.execute(f"""INSERT INTO premium_tracking ({", ".join(f'"{k}"' for k in cols)})
                          VALUES ({", ".join("?" * len(cols))}) ON CONFLICT(call_id) DO UPDATE SET
                          {", ".join(f'"{k}"=excluded."{k}"' for k in cols if k != "call_id")}""",
                      [row[k] for k in cols])

    def for_day(self, day: str) -> list[dict]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM premium_tracking WHERE day=? AND mode=? ORDER BY call_time, call_id", (day, self.mode))]

    def open_before(self, day: str) -> list[dict]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM premium_tracking WHERE status IN ('WAITING', 'TRACKING') AND day < ? AND mode=?",
            (day, self.mode))]

    def signals(self, day: str) -> list[sqlite3.Row]:
        """Every call understood by the bot on this day, whatever it decided to do with it."""
        return self.db.query("SELECT * FROM signals WHERE mode=? AND parsed_ok=1 AND substr(received_at, 1, 10)=? "
                             "ORDER BY id", (self.mode, day))

    def decision(self, signal_id: int) -> dict | None:
        rows = self.db.query("SELECT decision, decision_reason FROM signals WHERE id=?", (signal_id,))
        return dict(rows[0]) if rows else None


# ----------------------------------------------------------------------------- STOP / RESUME
class SwitchRepository:
    def __init__(self, db: Database, mode: str):
        self.db = db
        self.mode = mode

    def last(self) -> dict | None:
        rows = self.db.query("SELECT * FROM trading_switch WHERE mode=? ORDER BY id DESC LIMIT 1", (self.mode,))
        return dict(rows[0]) if rows else None

    def record(self, command: str, source: str) -> None:
        with self.db.transaction() as c:
            c.execute("INSERT INTO trading_switch (at, mode, command, source) VALUES (?, ?, ?, ?)",
                      (_now(), self.mode, command, source))


# ----------------------------------------------------------------------------- reports
class Reports:
    def __init__(self, db: Database, mode: str):
        self.db = db
        self.mode = mode

    def text(self, days: int = 30) -> str:
        import datetime as _dt
        since = (now_ist().date() - _dt.timedelta(days=days - 1)).isoformat()
        q = self.db.query
        lines = [f"=== {self.mode.upper()} report: last {days} day(s), since {since} ==="]

        calls = """(SELECT COALESCE(group_id, id) AS call_id, MIN(created_at) AS created_at, MIN(underlying) AS underlying,
                           SUM(pnl) AS pnl FROM trades WHERE mode=? AND status='CLOSED' AND created_at >= ?
                           GROUP BY call_id)"""
        daily = q(f"""
            SELECT substr(created_at, 1, 10) AS day,
                   COUNT(*) AS trades,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                   ROUND(COALESCE(SUM(pnl), 0), 2) AS pnl
            FROM {calls} GROUP BY day ORDER BY day""", (self.mode, since))
        lines.append("\nDaily P&L (closed trades)")
        if not daily:
            lines.append("  no closed trades")
        total_pnl = total_trades = total_wins = 0
        for r in daily:
            lines.append(f"  {r['day']}  trades {r['trades']:>3}  won {r['wins']:>3}  lost {r['losses']:>3}  P&L {r['pnl']:>10}")
            total_pnl += r["pnl"] or 0
            total_trades += r["trades"]
            total_wins += r["wins"] or 0
        if total_trades:
            lines.append(f"  TOTAL       trades {total_trades:>3}  win rate {100 * total_wins / total_trades:.0f}%"
                         f"  P&L {round(total_pnl, 2)}")

        by_index = q(f"""SELECT underlying, COUNT(*) AS trades,
                           SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                           ROUND(COALESCE(SUM(pnl), 0), 2) AS pnl
                        FROM {calls} GROUP BY underlying ORDER BY underlying""", (self.mode, since))
        if by_index:
            tags = {"NIFTY": "\U0001f537 NIFTY", "SENSEX": "\U0001f536 SENSEX"}
            lines.append("\nBy index")
            for r in by_index:
                rate = 100 * (r["wins"] or 0) / r["trades"] if r["trades"] else 0
                lines.append(f"  {tags.get(r['underlying'], r['underlying']):<10} trades {r['trades']:>3}  "
                             f"win rate {rate:.0f}%  P&L {r['pnl']}")

        by_exit = q("""SELECT COALESCE(exit_reason, '?') AS reason, COUNT(*) AS n, ROUND(SUM(pnl), 2) AS pnl
                       FROM trades WHERE mode=? AND status='CLOSED' AND created_at >= ?
                       GROUP BY reason ORDER BY n DESC""", (self.mode, since))
        if by_exit:
            lines.append("\nExits")
            for r in by_exit:
                lines.append(f"  {r['n']:>3} x {r['reason'][:70]}  (P&L {r['pnl']})")

        lines += self._premium_lines(since)

        slip = q("""SELECT
                      AVG(CASE WHEN market_entry = 0 THEN avg_fill_price - entry_trigger END) AS trig_slip,
                      AVG(CASE WHEN market_entry = 1 THEN avg_fill_price - ltp_at_signal END) AS mkt_slip,
                      SUM(market_entry) AS market_entries,
                      AVG(exit_chase_count) AS avg_chase,
                      SUM(CASE WHEN exit_chase_count > 0 THEN 1 ELSE 0 END) AS chased
                    FROM trades WHERE mode=? AND avg_fill_price IS NOT NULL AND created_at >= ?""",
                 (self.mode, since))[0]
        lines.append("\nExecution")
        lines.append(f"  avg entry slippage at trigger: {_fmt(slip['trig_slip'])} pts | "
                     f"market entries: {slip['market_entries'] or 0} (avg vs LTP {_fmt(slip['mkt_slip'])} pts)")
        lines.append(f"  exits that needed chasing: {slip['chased'] or 0}")

        decisions = q("""SELECT decision, COALESCE(decision_reason, '') AS reason, COUNT(*) AS n
                         FROM signals WHERE mode=? AND received_at >= ? AND parsed_ok = 1
                         GROUP BY decision, reason ORDER BY n DESC""", (self.mode, since))
        if decisions:
            lines.append("\nSignals received")
            for r in decisions:
                reason = f" - {r['reason'][:70]}" if r["reason"] else ""
                lines.append(f"  {r['n']:>3} x {r['decision']}{reason}")

        review = q("""SELECT created_at, tradingsymbol, note FROM trades
                      WHERE mode=? AND status='NEEDS_REVIEW' ORDER BY created_at DESC LIMIT 20""", (self.mode,))
        if review:
            lines.append("\n!!! NEEDS_REVIEW (check Kite)")
            for r in review:
                lines.append(f"  {r['created_at']} {r['tradingsymbol']}: {(r['note'] or '')[:90]}")
        return "\n".join(lines)

    TARGETS = (10, 15, 20, 25, 30, 40, 50, 75, 100)

    def _premium_lines(self, since: str) -> list[str]:
        rows = self.db.query("SELECT * FROM premium_tracking WHERE mode=? AND day >= ? ORDER BY day, call_time",
                             (self.mode, since))
        if not rows:
            return []
        lines = ["\nHow far every call went before its SL"]
        lines += [f"  {r['day']}  {r['call']}: {r['summary']}" for r in rows]
        for index in sorted({r["underlying"] for r in rows}):
            done = [r for r in rows if r["underlying"] == index and r["status"] in ("SL_HIT", "MARKET_CLOSE")]
            if not done:
                continue
            avg = sum(r["highest_points"] for r in done) / len(done)
            lines.append(f"\n{index}: what each target would have made ({len(done)} finished calls, "
                         f"average highest {avg:+.1f} points)")
            for target in self.TARGETS:
                hit = [r for r in done if r["highest_points"] >= target]
                missed = [r for r in done if r["highest_points"] < target]
                total = target * len(hit) + sum(
                    (r["sl_trigger"] if r["status"] == "SL_HIT" else r["last_premium"]) - r["start_price"] for r in missed)
                lines.append(f"  target +{target:<3}  hit {len(hit):>3} of {len(done):<3} "
                             f"({100 * len(hit) / len(done):>3.0f}%)  total {total:+.1f} points per unit")
            lines.append("  (before charges and slippage; missed targets count as SL, or the closing price)")
        return lines


def _fmt(value) -> str:
    return "-" if value is None else f"{value:.2f}"
