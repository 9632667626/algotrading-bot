#!/bin/bash
# One-time server setup for algobot on Ubuntu 24.04 (EC2). Run as root:
#   sudo bash setup_server.sh
# Safe to run again: it updates the code and keeps .env, the Telegram session and the database.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/9632667626/algotrading-bot.git}"
APP_DIR=/opt/algobot

echo "== packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3-venv python3-pip git sqlite3
timedatectl set-timezone Asia/Kolkata || true

echo "== 1 GB swap (safety buffer for the 1 GB t4g.micro)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== user and code"
id algobot >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin algobot
if [ -d "$APP_DIR/.git" ]; then
  sudo -u algobot git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO_URL" "$APP_DIR"
fi
mkdir -p "$APP_DIR/data" "$APP_DIR/logs"

echo "== python environment"
[ -d "$APP_DIR/venv" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip -q
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements-bot.txt" boto3

echo "== settings file"
if [ ! -f "$APP_DIR/.env" ]; then
  cat > "$APP_DIR/.env" <<'ENV'
# Fill in the values marked CHANGE_ME, then: sudo systemctl start algobot
TRADE_MODE=paper
KITE_API_KEY=CHANGE_ME
KITE_TOKEN_SOURCE=ssm
KITE_TOKEN_PARAM=/algobot/kite_access_token
AWS_REGION=ap-south-1
TELEGRAM_MODE=user
TELEGRAM_API_ID=CHANGE_ME
TELEGRAM_API_HASH=CHANGE_ME
TELEGRAM_PHONE=CHANGE_ME
TELEGRAM_CHANNEL_ID=CHANGE_ME
TELEGRAM_SESSION=/opt/algobot/data/trading_bot_session
LOTS_PER_TRADE=1
ORDER_PRODUCT=NRML
# LIVE_TRADING_CONFIRM=YES_I_ACCEPT_REAL_ORDERS
ENV
fi
chown -R algobot:algobot "$APP_DIR"
chmod 600 "$APP_DIR/.env"

echo "== systemd"
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable algobot-start.timer algobot-stop.timer algobot-backup.timer
systemctl start algobot-start.timer algobot-stop.timer algobot-backup.timer

echo
echo "Setup done. Next (see deploy/DEPLOY.md):"
echo "  1. sudo nano $APP_DIR/.env                       # fill in CHANGE_ME values"
echo "  2. sudo -u algobot $APP_DIR/venv/bin/python $APP_DIR/run_bot.py --telegram-login"
echo "  3. sudo systemctl start algobot && journalctl -u algobot -f"
