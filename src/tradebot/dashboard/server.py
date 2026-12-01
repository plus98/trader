"""Read-only dashboard. Serves one HTML page + a JSON snapshot of the journal.

Display only: there are no POST routes and nothing here can place or cancel orders.
Binds to 127.0.0.1 by default; reach it remotely through an SSH tunnel, not by exposing it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import learning
from ..journal import Journal

log = logging.getLogger(__name__)
INDEX = (Path(__file__).parent / "index.html").read_bytes()


def snapshot(j: Journal) -> dict:
    eq = j.rows("SELECT ts, equity FROM equity ORDER BY ts")
    if len(eq) > 1500:  # keep the payload small; always keep the newest point
        step = len(eq) // 1500 + 1
        eq = eq[::step] + ([eq[-1]] if (len(eq) - 1) % step else [])
    closed = j.rows("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 50")
    stats = j.rows("""SELECT COUNT(*) n, COALESCE(SUM(pnl),0) pnl, SUM(pnl>0) wins,
                      AVG(r_multiple) avg_r FROM closed_trades""")[0]
    decisions = j.rows("""SELECT id, ts, symbol, strategy, action, reason, outcome, detail, review,
                          cf_r, cf_exit FROM decisions ORDER BY id DESC LIMIT 40""")
    for d in decisions:
        d["review"] = json.loads(d["review"]) if d["review"] else None
    status = j.get("status") or {}
    boards = {k[len("leaderboard:"):]: json.loads(v) for k, v in
              ((r["key"], r["value"]) for r in j.rows("SELECT key, value FROM kv WHERE key LIKE 'leaderboard:%'"))}
    rel = {}
    for r in j.rows("""SELECT channel, SUM(outcome='win') w, SUM(outcome='loss') l, COUNT(*) n,
                       AVG(return_pct) avg_ret FROM channel_signals WHERE evaluated=1 GROUP BY channel"""):
        w, l = r["w"] or 0, r["l"] or 0
        rel[r["channel"]] = {"reliability": round((w + 2) / (w + l + 4), 3), "wins": w, "losses": l,
                             "scored": r["n"], "avg_return_pct": round(r["avg_ret"] or 0, 2)}
    day = int(time.time()) - int(time.time()) % 86400
    usage = j.rows("""SELECT COUNT(*) calls, COALESCE(SUM(ok),0) ok, COALESCE(SUM(input_tokens),0) tin,
                      COALESCE(SUM(output_tokens),0) tout, COALESCE(SUM(api_equivalent_usd),0) usd
                      FROM llm_calls WHERE ts>=?""", (day,))[0]
    usage["by_purpose"] = j.rows("SELECT purpose, COUNT(*) n FROM llm_calls WHERE ts>=? GROUP BY purpose", (day,))
    return {
        "status": status,
        "llm_today": usage,
        "llm_recent": j.rows("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 20"),
        "equity": [[r["ts"], r["equity"]] for r in eq],
        "positions": [p.__dict__ for p in j.positions().values()],
        "stats": {"trades": stats["n"], "pnl": stats["pnl"], "wins": stats["wins"] or 0,
                  "avg_r": stats["avg_r"]},
        "closed": closed,
        "decisions": decisions,
        "lessons": j.active_lessons(50),
        "channels": rel,
        "signals": j.rows("""SELECT ts, channel, is_signal, symbol, direction, confidence, summary,
                             outcome, return_pct FROM channel_signals ORDER BY id DESC LIMIT 30"""),
        "leaderboards": boards,
        "optimizations": j.rows("SELECT * FROM optimizations ORDER BY id DESC LIMIT 15"),
        "active_params": j.rows("SELECT * FROM active_params"),
        "calibration": learning.calibration(j),
        "events": j.rows("SELECT * FROM events ORDER BY id DESC LIMIT 60"),
    }


def make_handler(j: Journal):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", INDEX)
            elif self.path == "/api/state":
                try:
                    body = json.dumps(snapshot(j), default=str).encode()
                    self._send(200, "application/json", body)
                except Exception as e:  # pragma: no cover
                    self._send(500, "application/json", json.dumps({"error": str(e)}).encode())
            else:
                self._send(404, "text/plain", b"not found")

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                        "script-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    return H


def serve(journal: Journal, host: str = "127.0.0.1", port: int = 8765, background: bool = True):
    httpd = ThreadingHTTPServer((host, port), make_handler(journal))
    log.info("dashboard on http://%s:%d", host, port)
    if background:
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard")
        t.start()
        return httpd
    httpd.serve_forever()
