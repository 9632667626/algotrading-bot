#!/bin/bash
# Pull the latest code from GitHub and restart the bot if it is running.  sudo bash /opt/algobot/deploy/update.sh
set -euo pipefail
cd /opt/algobot
sudo -u algobot git pull --ff-only
sudo -u algobot venv/bin/pip install -q -r requirements-bot.txt boto3
cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/ && systemctl daemon-reload
if systemctl is-active --quiet algobot; then systemctl restart algobot; echo "restarted"; else echo "updated (bot not running)"; fi
