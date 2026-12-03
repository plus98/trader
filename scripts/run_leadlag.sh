#!/usr/bin/env bash
# Keeps the Binance -> Nobitex lead-lag recorder running (paper only, public data, no API keys).
# Start it inside tmux:  tmux new -d -s tradebot-leadlag scripts/run_leadlag.sh
cd "$(dirname "$0")/.." || exit 1
mkdir -p data/logs
while true; do
  echo "$(date -u +%FT%TZ) starting lead-lag recorder" | tee -a data/logs/supervisor.log
  # a clean environment: this process must never see exchange or Telegram secrets
  env -i PATH="$PATH" HOME="$HOME" LANG=C.UTF-8 .venv/bin/python -m tradebot.leadlag --db data/leadlag.db 2>&1 \
    | tee -a data/logs/leadlag.log
  echo "$(date -u +%FT%TZ) recorder exited (${PIPESTATUS[0]}), restarting in 30s" | tee -a data/logs/supervisor.log
  sleep 30
done
