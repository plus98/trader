"""Read-only dashboard. Serves one HTML page + a JSON snapshot of the journal.

Display only: there are no POST routes and nothing here can place or cancel orders.
Binds to 127.0.0.1 by default; reach it remotely through an SSH tunnel, not by exposing it.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bisect
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import learning
from ..journal import Journal
from ..marketdata import HEADLINE, usd_rate_series
from .summary import Agent, summary

log = logging.getLogger(__name__)
INDEX = (Path(__file__).parent / "index.html").read_bytes()


def _downsample(rows: list, n: int = 1500) -> list:
    if len(rows) <= n:
        return rows
    step = len(rows) // n + 1
    return rows[::step] + ([rows[-1]] if (len(rows) - 1) % step else [])


def account_view(j: Journal, shared: Journal | None) -> dict:
    """Whole-account value over time in Toman and US dollars, continuous across a change of the
    account's own currency (old rows are in Toman, rows after the switch in USDT).

    Dollars use the free-market USD rate from nerkh.io (step-wise: the latest rate known at each
    moment). Before the first nerkh price, or without a token, Wallex's USDT price is used.
    Benchmarks (hold BTC / hold USDT from the recorded start) are scaled the same way."""
    rows = _downsample(j.rows("SELECT ts, COALESCE(account, equity) v, usdt_tmn, unit, btc_usdt "
                              "FROM equity ORDER BY ts"))
    usd = usd_rate_series(shared) if shared else []
    usd_ts = [t for t, _ in usd]
    bench = j.get("bench_start") or {}
    pts, sources, hold_btc, hold_usdt = [], set(), [], []
    for r in rows:
        if r["unit"] == "USDT":
            usdt_v = r["v"]
            tmn = r["v"] * r["usdt_tmn"] if r["usdt_tmn"] else None
        else:
            tmn = r["v"]
            usdt_v = r["v"] / r["usdt_tmn"] if r["usdt_tmn"] else None
        i = bisect.bisect_right(usd_ts, r["ts"]) - 1
        if i >= 0 and tmn is not None:
            dollars, src = tmn / usd[i][1], "nerkh"
        else:
            dollars, src = usdt_v, ("usdt" if usdt_v is not None else None)
        sources.add(src)
        pts.append([r["ts"], tmn, dollars])
        if bench and r["ts"] >= bench["ts"] and usdt_v and dollars:
            k = dollars / usdt_v                       # same conversion the account gets
            hold_usdt.append([r["ts"], bench["equity_usdt"] * k])
            if r["btc_usdt"]:
                hold_btc.append([r["ts"], bench["equity_usdt"] * r["btc_usdt"] / bench["btc_usdt"] * k])
    label = ("free-market USD rate (nerkh.io)" if sources == {"nerkh"} else
             "Wallex USDT price" if sources <= {"usdt", None} else
             "Wallex USDT price, then free-market USD (nerkh.io) once available")
    last_ts = j.rows("SELECT MAX(ts) t FROM holdings")[0]["t"]
    hold = j.rows("SELECT asset, qty, price, value FROM holdings WHERE ts=? ORDER BY value DESC",
                  (last_ts,)) if last_ts else []
    last = rows[-1] if rows else None
    cur_rate = usd[-1][1] if usd else (last["usdt_tmn"] if last and last["usdt_tmn"] else None)
    for h in hold:   # holdings are stored in the account currency of that moment
        if last and last["unit"] == "USDT" and last["usdt_tmn"]:
            h["value"] = h["value"] * last["usdt_tmn"]
        h["value_usd"] = h["value"] / cur_rate if cur_rate else None
    return {"points": pts, "usd_source": label, "usd_rate": cur_rate, "holdings": hold,
            "holdings_ts": last_ts, "benchmarks": {"start": bench.get("ts"), "hold_btc": hold_btc,
                                                   "hold_usdt": hold_usdt}}


def rates_view(shared: Journal | None, max_calls: int = 6) -> dict:
    if not shared:
        return {}
    latest = shared.get("nerkh_latest") or {}
    prices = latest.get("prices", {})
    calls = shared.rows("SELECT COUNT(*) n FROM api_calls WHERE provider='nerkh' AND ts>?",
                        (int(time.time()) - 86400,))[0]["n"]
    return {"ts": latest.get("ts"), "calls_24h": calls, "max_calls": max_calls,
            "items": [{"symbol": k, **prices[k]} for k in HEADLINE if k in prices]}


def macro_view(j: Journal) -> dict:
    acc = j.rows("""SELECT channel, asset, SUM(outcome='hit') hits, SUM(outcome='miss') misses,
                    SUM(outcome='flat') flat FROM macro_claims WHERE outcome IN ('hit','miss','flat')
                    GROUP BY channel, asset ORDER BY channel, asset""")
    for a in acc:
        a["reliability"] = round(((a["hits"] or 0) + 2) / ((a["hits"] or 0) + (a["misses"] or 0) + 4), 3)
    posts = j.rows("""SELECT p.id, p.ts, p.channel, p.event_type, p.summary,
                      GROUP_CONCAT(c.asset || ':' || c.direction, ' ') claims
                      FROM macro_posts p LEFT JOIN macro_claims c ON c.post_id = p.id
                      WHERE p.relevant = 1 GROUP BY p.id ORDER BY p.ts DESC LIMIT 15""")
    stats = j.rows("""SELECT COUNT(*) n, SUM(parsed=0) pending, SUM(relevant=1) relevant
                      FROM macro_posts""")[0]
    return {"view": j.get("macro_view"), "posts": posts, "accuracy": acc, "stats": stats}


def snapshot(j: Journal, shared: Journal | None = None, max_calls: int = 6) -> dict:
    eq = _downsample(j.rows("SELECT ts, equity FROM equity ORDER BY ts"))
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
        "account": account_view(j, shared),
        "macro": macro_view(j),
        "universe": j.get("universe"),
        "rates": rates_view(shared, max_calls),
        "context": shared.get("context_feeds") if shared else None,
        "experiments": [x for x in (j.get("experiment_crash_rebound"), j.get("experiment_gap_rebound"),
                                    _leadlag_score()) if x],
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


def _finite(o):
    """Browsers reject Infinity/NaN in JSON (Python emits them, e.g. a profit factor with no
    losing trades). Replace them with null."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _finite(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite(v) for v in o]
    return o


def to_json(obj) -> bytes:
    return json.dumps(_finite(obj), default=str, allow_nan=False).encode()


APP_DIR = Path(__file__).parent / "app"          # built Persian UI (see ui/ in the repo)
_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
          ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
          ".json": "application/json"}


def _leadlag_score() -> dict | None:
    """Scoreboard of the separate lead-lag recorder, if it has ever run (read-only)."""
    try:
        from ..leadlag import scoreboard
        return scoreboard("data/leadlag.db")
    except Exception:
        return None


def default_agents(journal: Journal, name: str = "wallex") -> list[Agent]:
    """The agent serving this dashboard plus any other agent journal found next to it."""
    agents = [Agent(name, name.capitalize(), journal)]
    other = Path("data/nobitex/live/journal.db")
    if name != "nobitex" and other.exists():
        agents.append(Agent("nobitex", "Nobitex", Journal(other)))
    return agents


def make_handler(j: Journal, shared: Journal | None = None, max_calls: int = 6,
                 agents: list[Agent] | None = None):
    agents = agents or [Agent("wallex", "Wallex", j)]

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            if path in ("/", "/index.html") and (APP_DIR / "index.html").exists():
                self._file(APP_DIR / "index.html")
            elif path in ("/", "/index.html", "/advanced"):
                self._send(200, "text/html; charset=utf-8", INDEX)
            elif path == "/api/state":
                self._json(lambda: snapshot(j, shared, max_calls))
            elif path == "/api/summary":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                self._json(lambda: summary(agents, agent=q.get("agent", "all"), market=q.get("market", "all"),
                                           unit=q.get("unit", "usdt"), range_=q.get("range", "7d")))
            elif path.startswith(("/assets/", "/fonts/")) or path in ("/favicon.svg",):
                f = (APP_DIR / path.lstrip("/")).resolve()
                if APP_DIR.resolve() in f.parents and f.is_file():
                    self._file(f)
                else:
                    self._send(404, "text/plain", b"not found")
            else:
                self._send(404, "text/plain", b"not found")

        def _json(self, fn):
            try:
                self._send(200, "application/json", to_json(fn()))
            except Exception as e:  # pragma: no cover
                log.exception("dashboard api failed")
                self._send(500, "application/json", json.dumps({"error": str(e)}).encode())

        def _file(self, f: Path):
            ctype = _TYPES.get(f.suffix, "application/octet-stream")
            self._send(200, ctype, f.read_bytes(), cache=f.suffix != ".html")

        def _send(self, code, ctype, body, cache=False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                        "script-src 'self' 'unsafe-inline'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    return H


def serve(journal: Journal, host: str = "127.0.0.1", port: int = 8765, background: bool = True,
          shared: Journal | None = None, max_calls: int = 6, agents: list[Agent] | None = None):
    httpd = ThreadingHTTPServer((host, port), make_handler(journal, shared, max_calls, agents))
    log.info("dashboard on http://%s:%d", host, port)
    if background:
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard")
        t.start()
        return httpd
    httpd.serve_forever()
