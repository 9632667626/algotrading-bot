#!/bin/bash
# Consistent copy of the live SQLite database; keeps the last 14 daily copies.
set -euo pipefail
cd /opt/algobot
mkdir -p data/backups
[ -f data/algobot.db ] || exit 0
sqlite3 data/algobot.db ".backup 'data/backups/algobot-$(date +%F).db'"
ls -1t data/backups/algobot-*.db | tail -n +15 | xargs -r rm --
