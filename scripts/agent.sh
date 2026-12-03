#!/usr/bin/env bash
# One command for the live agents:
#   scripts/agent.sh [nobitex] status | start | stop | restart | cost [days]
#   scripts/agent.sh leadlag  status | start | stop | restart      (paper-only Binance->Nobitex recorder)
# Without "nobitex" it controls the Wallex agent.
cd "$(dirname "$0")/.." || exit 1
SESSION=tradebot CONFIG=config.yaml JOURNAL=data/live/journal.db
if [ "$1" = "nobitex" ]; then
  SESSION=tradebot-nobitex CONFIG=config.nobitex.yaml JOURNAL=data/nobitex/live/journal.db
  shift
fi
RUNNER="CONFIG=$CONFIG scripts/run_live.sh"
if [ "$1" = "leadlag" ]; then
  SESSION=tradebot-leadlag RUNNER=scripts/run_leadlag.sh LEADLAG=1
  shift
fi
export JOURNAL

running() { tmux has-session -t "$SESSION" 2>/dev/null; }

status() {
  if running; then echo "process : running (tmux session '$SESSION')"; else echo "process : STOPPED"; fi
  if [ -n "$LEADLAG" ]; then .venv/bin/python -m tradebot.leadlag --score; return; fi
  .venv/bin/python - <<'EOF'
import json, os, sqlite3, time
try:
    c = sqlite3.connect(f"file:{os.environ['JOURNAL']}?mode=ro", uri=True)
    s = json.loads(c.execute("SELECT value FROM kv WHERE key='status'").fetchone()[0])
except Exception as e:
    print("journal : unreadable", e); raise SystemExit
age = int(time.time() - s.get("ts", 0))
print("heartbeat:", f"{age}s ago - {'OK, working' if age < 180 else 'NOT updating (check data/logs/)'}")
print("account :", f"{s.get('equity', 0):,.2f} {s.get('quote', '')}", "| new entries PAUSED (kill switch)" if s.get("killed") else "")
day = int(time.time()) - 86400
n, usd = c.execute("SELECT COUNT(*), COALESCE(SUM(api_equivalent_usd),0) FROM llm_calls WHERE ts>=?", (day,)).fetchone()
print("claude  :", f"{n} calls in 24h, ~${usd:.2f} at API prices (paid by your subscription)")
for ts, lvl, kind, msg in c.execute("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT 5").fetchall()[::-1]:
    print(time.strftime("  %m-%d %H:%M", time.localtime(ts)), f"[{kind}]", msg[:110])
EOF
}

case "$1" in
  status|"") status ;;
  start)   if running; then echo "already running"; else tmux new -d -s "$SESSION" "$RUNNER" && echo "started"; fi ;;
  stop)    if running; then tmux kill-session -t "$SESSION" && echo "stopped"; else echo "was not running"; fi ;;
  restart) if running; then tmux kill-session -t "$SESSION"; sleep 2; fi
           tmux new -d -s "$SESSION" "$RUNNER" && echo "restarted" ;;
  cost)    .venv/bin/tradebot -c "$CONFIG" llm-cost --mode live --days "${2:-7}" ;;
  *) echo "usage: scripts/agent.sh [nobitex] status | start | stop | restart | cost [days]"; exit 1 ;;
esac
