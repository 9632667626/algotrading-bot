# Telegram → Zerodha signal bot (rewrite)

New code lives in `algobot/` and is started with `run_bot.py`. The old `src/` code is untouched; delete it once you're happy with the new bot.

## Setup (once)

```
pip install -r requirements-bot.txt
```

Copy the settings you need from `bot_settings.example` into `.env`.

## Every trading day

```
python generate_kite_token.py      # fresh Kite token (expires daily)
python run_bot.py --paper          # simulated, with live prices
python run_bot.py --live           # real orders
python run_bot.py --status         # today's trades
python run_bot.py --report         # P&L, win rate, slippage, skipped signals (last 30 days)
python run_bot.py --report 7       # same, last 7 days
python run_bot.py --trade <id>     # every action taken for one trade, with times
python run_bot.py --parse "Nifty 23500PE\nGood Above @ 180\nSl : 160"
```

The first Telegram run in user mode asks for the login code Telegram sends to your phone. After that it reuses `trading_bot_session.session`.

## What happens to a signal

1. The message is parsed for the underlying, strike, CE/PE, the "Good Above" price, the SL, and an optional "Target". Anything else is ignored.
2. **Repeat signals for the same strike/type:**
   - **Same entry price** as a running trade: ignored (the channel reposted it).
   - **New entry price** while the earlier entry is still waiting: the old order is cancelled and the new one placed. If the old one filled just before the cancel, it keeps its GTT and the new signal becomes a second trade.
   - **New entry price** after the earlier trade has filled: taken as a second trade with its own GTT.
   - The bot never re-enters on its own. A new trade only comes from a new Telegram message.
3. These checks run in order:
   - weekends are skipped
   - signals after `ENTRY_CANCEL_TIME` are skipped
   - signals before 09:15 are ignored or queued (`OUTSIDE_HOURS_ACTION`)
4. The nearest-expiry option is looked up in the Kite instrument list. NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY use NFO; SENSEX/BANKEX use BFO. Lot size and tick size come from Kite.
5. **Live only:** if Kite already has an open BUY order or a position in that option that this bot didn't place, the signal is skipped. That could be a manual trade, the old bot, or another PC.
6. If LTP is **already above the entry** (e.g. entry 165, LTP 170), the bot **buys at market** right away. It sends a LIMIT at LTP + 2 so the fill can't be far above the LTP. SL stays from the message, and **target = actual fill + 10** (fill 171 → target 181). If that order hasn't filled within 20 s, it is cancelled. **If LTP is more than 10 points above the entry** (`MAX_CHASE_POINTS`), the signal is ignored: entry 165, LTP 177 → ignored; LTP 175 → bought. Set `ABOVE_TRIGGER_ACTION=skip` to never buy above the entry.
7. Otherwise a **BUY SL-limit** order goes in: trigger = signal price, limit = trigger + `ENTRY_LIMIT_BUFFER` (default 1, e.g. 150 → 151). Qty = `LOTS_PER_TRADE` × lot size. SL-M isn't used because NSE doesn't allow it for options.
8. Every `POLL_INTERVAL_SECONDS` the bot checks the order:
   - **Filled:** a SELL two-leg OCO GTT is placed for the filled qty. SL trigger = message SL − `SL_TRIGGER_OFFSET` (1), sell limit = trigger − `SL_LIMIT_BUFFER` (2). For example, SL 180 → trigger 179 → limit 177. Target = the message's target, or average fill + `TARGET_POINTS` if the message has none.
   - **Partly filled** for `PARTIAL_FILL_WAIT_SECONDS`: the rest is cancelled and the filled qty is protected.
   - **Rejected/cancelled with nothing filled:** logged, no GTT.
   - **Still pending at `ENTRY_CANCEL_TIME`:** cancelled.
   - **Price already beyond SL or target at fill time:** an immediate LIMIT exit is placed instead of the GTT.
9. **Exit verification:** when the GTT triggers, the bot follows the exit order Kite placed. The trade is marked CLOSED, with exit price and P&L, only when that order is COMPLETE **and** Kite positions show the quantity is flat. If the exit order hasn't filled after 5 seconds (for example the price gapped below the limit), the bot **chases** it. Every 3 seconds it moves the limit to LTP − 1, up to 10 times. If the exit is rejected, or still not filled within `EXIT_FILL_TIMEOUT_SECONDS`, the bot logs **NEEDS_REVIEW**.
10. **Telegram alerts:** you get a message for every entry placed, fill + GTT, exit with P&L, skipped signal and NEEDS_REVIEW. In user mode they go to your own "Saved Messages".

Every step is logged to the console and `logs/algobot.log`, and stored in the database (below), so a restart resumes monitoring. Stopping the bot (Ctrl+C) cancels entries that are still pending, so nothing fills unprotected while it's off.

`run_bot.py` refuses to start if another copy, or the old `src/main.py` bot, is already running, and vice versa.

**NEEDS_REVIEW** in the log means a position may be unprotected or not exited. Open Kite and fix it by hand.

## SENSEX

SENSEX calls (e.g. `Sensex 85000CE / Good Above @ 250 / Sl : 230`) work exactly like NIFTY calls. The bot
looks the option up on BSE's F&O segment (BFO), uses Kite's SENSEX lot size, and places the entry, GTT and
exits on BFO. NIFTY and SENSEX calls can run at the same time. Any trade setting can be different for
SENSEX by prefixing it, e.g. `SENSEX_TARGET_POINTS=20` (see `bot_settings.example`). Your Zerodha account
needs the BSE F&O segment enabled.

## STOP and RESUME

Send **`STOP`** (or `Stop trading`, `Stop the bot`) as the whole message, in your own Telegram *Saved Messages* or in
the signal channel. New calls are ignored and entries that aren't bought yet are cancelled. A call already bought is
**not sold**: it keeps its SL and target, and exit messages still work. It stays stopped after a restart and on later
days, until you send **`RESUME`**. A command sent while the bot is off is obeyed when it starts.

`RESUME_IN_CHANNEL=false` limits RESUME to Saved Messages, for a channel where others can post. Saved Messages needs
`TELEGRAM_MODE=user`. Ignored calls are still followed in `premium_tracking`. Log tag: `[STOP]`, table `trading_switch`.

## Avoid and typing mistake

**Avoid** (or **Ignore**) discards calls posted earlier by the same channel that aren't bought yet (their Kite order is cancelled):
`Avoid` / `Avoid All` = every call, `Avoid Nifty` / `Sensex avoid` / `Avoid CE` / `Avoid 25650PE` = only those. A
call that is already bought is NOT sold: its SL and target stay, and you get an alert. Calls posted after the
message are traded normally. Advice like "avoid big quantity" or "avoid overtrading" is ignored.

**Typing mistake** (or `Mistake`, `Typo`) discards the previous call at once, and the next call replaces it. If the
previous call was already bought: a corrected call for the same option updates its SL/target instead of buying
again; for a different option the new call is traded and the bought one keeps its SL and target (with an alert).

Log lines start with `[AVOID]` and `[MISTAKE]`.

## Exit messages from the channel

The wording varies, so the keywords **Risky** and **Exit** decide: `Risky Exit Now @ 160`, `Risky Exit`, `Exit`,
`Risky`. Not treated as an exit: "don't exit", "exit done", "exit if ...", questions, a new call that says risky,
and "risky trade, small qty". If such a message comes while a call is live, you get an alert so you can decide.

On an exit message the bot sells the running call at the
current price: it removes the SL/target GTT, checks the position in Kite, then sells at the best price
available (never more than `EXIT_MESSAGE_BUFFER`, 2 points, below the price it just read; chased if it doesn't fill). If only part of the entry was bought, the rest is cancelled.

An exit message is for the call that is live in the account: with one live call, that one is sold. With
several live calls, the bot uses what the message says (index, strike, CE/PE), the call it replies to, or the one whose
price is near the price in the message (within 10 points or 10%). If that isn't clear, **nothing is sold**, SL
and target stay active, and you get an alert. If a sell fails, the SL/target is put back. Turn it off with
`EXIT_ON_MESSAGE=false`.

Every step is logged with the tag `[RISKY EXIT]`: `grep "RISKY EXIT" logs/algobot.log`. In the database, such a
trade has `exit_reason = EXIT_MESSAGE` and the channel's words in `exit_message`.

## Funds

If the free cash doesn't cover `LOTS_PER_TRADE`, the bot buys as many lots as it does cover (10 configured,
money for 7 → 7 lots) and says so in the alert. Charges are included. Pledged collateral isn't counted,
because it can't pay an option premium. Below `MIN_LOTS_PER_TRADE` (default 1) the call is skipped.

A waiting order at Kite blocks its money. So with CE and PE calls posted together, the first one is placed
and the second gets the lots the remaining cash covers, or is skipped if that is none.
Settings: `MIN_LOTS_PER_TRADE`, `FUNDS_RESERVE`, `PAPER_FUNDS` (paper mode).

## Large orders (above the exchange freeze limit)

One order can be at most 27 lots for NIFTY and 50 lots for SENSEX (exchange freeze limits). If
`LOTS_PER_TRADE` is bigger, the bot splits the call into several identical orders, e.g. NIFTY 60 lots →
27 + 27 + 6. Each order gets its own GTT (so exits are also within the limit) and its own exit
tracking/chase. You get one ⏳ entry alert and one 🟢/🔴 result alert with the combined P&L; SL/target
updates and entry changes apply to all orders of the call. Calls within the limit work exactly as before.

## Database (`data/algobot.db`, SQLite)

All database code is in `algobot/db.py`; the trading logic has no SQL.

| Table | One row per | Holds |
|---|---|---|
| `signals` | Telegram message | raw text, parsed values, decision (TRADED / REPEAT_IGNORED / SKIPPED / NOT_A_SIGNAL / ...) and reason. A Telegram message can only be stored once, so it can never be traded twice, even after a restart. |
| `trades` | trade | plan, entry order, fill price and time, GTT, exit order, exit price, chase steps, P&L, status |
| `events` | action | timeline: order placed, fills, cancels, GTT placed/triggered, chase steps, alerts, every status change, with the exact values |
| `premium_tracking` | call, bought or not | how high the premium went before the SL, even after the target was hit (see below) |

- The message is saved **before** the bot acts on it, and the trade **before** each order is sent.
- If you add a field to `Trade` later, it's added to the database automatically at startup.
- An old `data/trades.json` is imported once and renamed `trades.imported.json`.
- Open the file with the free **DB Browser for SQLite** app, even while the bot is running.
- Back it up regularly (on AWS: a daily copy to S3).

### How far each call went (`premium_tracking`)

Every call the bot reads is followed, **bought or not**. Points count from the bot's buy price, or from the
call's entry level if it wasn't bought. The bot keeps following after the target is hit and the trade is
closed, until the premium touches the SL, or 15:30 if it never does. Example, "25650 CE above 170, SL 150":

| Column | Example | Meaning |
|---|---|---|
| `summary` | Bought at 170, target 180 hit at 10:05, highest 225 (+55 points) at 10:40, then hit SL 150 at 11:20 | the whole story |
| `bot_bought` / `not_bought_reason` | YES | or NO, and why |
| `highest_premium` / `highest_at` | 225 / 10:40:05 | highest price, and when |
| `highest_points` / `highest_percent` | 55 / 32.4 | rise from the start price |
| `exit_price` / `trade_points` | 180 / 10 | where the bot sold |
| `points_missed` / `rupees_missed` | 45 / 2925 | highest price minus exit price (and x quantity) |
| `status` | SL_HIT | see `PREMIUM_COLUMNS` in `algobot/db.py` |

`python run_bot.py --report` also shows, per index, what a target of +10, +15, ... +100 points would have made.

It checks every 5 seconds and uses the day's high/low to catch spikes in between. After a restart or lost
connection, the missing time is filled in from Kite's 1-minute candles. If prices can't be read for 3
minutes you get a Telegram alert and it keeps retrying. Calls posted while the bot is off aren't seen.

## Running on AWS

See [deploy/DEPLOY.md](deploy/DEPLOY.md): EC2 t4g.micro in Mumbai, systemd timers (Mon–Fri 08:30–15:45 IST), and a 20-second Kite login from your phone each morning via a Telegram link.

## Tests

```
python -m pytest tests_algobot -q
```

These use a fake Kite client. No network or orders are involved.
