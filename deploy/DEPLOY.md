# Deploying algobot on AWS EC2

## What runs where

| Piece | AWS service | Job |
|---|---|---|
| The bot | EC2 `t4g.micro`, Ubuntu 24.04, Mumbai (`ap-south-1`) | Runs Mon–Fri 08:30–15:45 IST (systemd timers) |
| Fixed IP for Kite | Elastic IP | Whitelist it in the Kite developer console |
| Kite login receiver | Lambda + Function URL (`deploy/lambda_kite_login.py`) | Kite redirects here after you log in on your phone |
| Secrets | SSM Parameter Store (SecureString) | `/algobot/kite_api_secret` (you enter it), `/algobot/kite_access_token` (written daily by the Lambda) |
| Server access | Systems Manager Session Manager | Browser terminal; **no inbound ports open** |
| Backups | Daily SQLite copy on the server + daily EBS snapshot (7 kept) | |

## Your day (fully automatic except one tap)

1. **08:30**: the bot starts and sends you **"🔑 Tap to log in to Kite"** on Telegram (your *Saved Messages*).
2. You tap it, log in on Kite (user ID, password, TOTP), and see **"✅ Logged in"**.
3. Within ~10 s the bot replies **"✅ Bot running – Kite OK"** and trades as usual.
   - No login by 09:05: you get a reminder. No login by 15:00: no trading that day.
4. **15:45**: the bot stops and sends you the day's summary with P&L.

Automating the Kite login itself (stored password + TOTP) is against the exchange rules Zerodha enforces,
so the one tap stays manual on purpose.

## One-time setup after the AWS resources exist

In the AWS console: **EC2 → Instances → algobot → Connect → Session Manager → Connect**, then:

```bash
sudo nano /opt/algobot/.env          # fill in every CHANGE_ME (Kite API key, Telegram API id/hash/phone, channel)
sudo -u algobot /opt/algobot/venv/bin/python /opt/algobot/run_bot.py --telegram-login   # enter the Telegram code
sudo systemctl start algobot         # first run now (afterwards the timers start it every trading day)
journalctl -u algobot -f             # watch the log (Ctrl+C to stop watching)
```

Kite developer console (developers.kite.trade → your app):
- **Redirect URL** → the Lambda Function URL
- **Allowed IPs** → the Elastic IP

SSM Parameter Store (AWS console → region **Mumbai** → Systems Manager → Parameter Store → Create parameter), both type **SecureString**:
- `/algobot/kite_api_key` = your Kite API key
- `/algobot/kite_api_secret` = your Kite API secret

## Everyday commands (Session Manager terminal)

```bash
journalctl -u algobot -f                               # live log
sudo systemctl status algobot                          # running?
systemctl list-timers 'algobot*'                       # next start/stop/backup
cd /opt/algobot && sudo -u algobot venv/bin/python run_bot.py --report     # P&L report
sudo bash /opt/algobot/deploy/update.sh                # pull latest code from GitHub and restart
```

Going live: set `TRADE_MODE=live` and `LIVE_TRADING_CONFIRM=YES_I_ACCEPT_REAL_ORDERS` in `.env`,
then `sudo systemctl restart algobot`. Only after you're happy with paper results.
