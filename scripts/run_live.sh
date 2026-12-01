#!/usr/bin/env bash
# Keeps the live agent running: restarts it 30 s after any exit (crash, network loss, reboot of
# the exchange API...). Start it inside tmux:  tmux new -d -s tradebot scripts/run_live.sh
# Stop:  tmux kill-session -t tradebot     Pause entries only:  .venv/bin/tradebot kill --mode live
cd "$(dirname "$0")/.." || exit 1
CONFIG="${CONFIG:-config.yaml}"          # e.g. CONFIG=config.nobitex.yaml for a second venue
NAME="$(basename "$CONFIG" .yaml)"
mkdir -p data/logs
while true; do
  echo "$(date -u +%FT%TZ) starting live agent ($CONFIG)" | tee -a data/logs/supervisor.log
  .venv/bin/tradebot -c "$CONFIG" run --live --yes 2>&1 | tee -a "data/logs/live-$NAME.log"
  echo "$(date -u +%FT%TZ) agent exited (${PIPESTATUS[0]}), restarting in 30s" | tee -a data/logs/supervisor.log
  sleep 30
done
