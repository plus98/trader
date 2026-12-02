"""Paper-only experiments that run next to the live agent on real prices, never with real orders.

A rule that looked good on a short backtest goes here first. It records what it WOULD have done
at the live ask/bid of that moment (so crash-time spreads are real, not assumed), and it earns a
place in live trading only by passing a pre-registered gate.

crash_rebound: after a market falls >= ``drop_pct`` over ``lookback_h`` closed hourly bars, buy
at the ask and sell at the bid ``hold_h`` hours later. Evidence so far (Wallex, Oct-Nov 2026,
hourly, fees and spreads included): +8%/trade (+4% averaged per day) but only 18 distinct crash days, one of which
(2026-11-10) carried a third of the trades. Too thin to trade, worth measuring.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import time

from .config import CrashReboundCfg
from .exchange.base import closed_only
from .journal import Journal
from .models import MarketStats

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_trades (
  id INTEGER PRIMARY KEY, name TEXT, symbol TEXT, quote TEXT, signal_ts INTEGER,
  entry_ts INTEGER, entry_price REAL, entry_spread_pct REAL, entry_usdt_tmn REAL,
  exit_due INTEGER, exit_ts INTEGER, exit_price REAL, exit_usdt_tmn REAL,
  fee_rate REAL, ret_pct REAL, detail TEXT);
"""
FEES = {"TMN": 0.003, "USDT": 0.0013}      # Wallex taker fees (checked 2026-12-02)


def _quote(symbol: str) -> str | None:
    return "USDT" if symbol.endswith("USDT") else "TMN" if symbol.endswith("TMN") else None


class CrashRebound:
    name = "crash_rebound"

    def __init__(self, journal: Journal, data_ex, cfg: CrashReboundCfg):
        self.j, self.ex, self.cfg = journal, data_ex, cfg
        with self.j._lock:
            self.j.db.executescript(SCHEMA)

    # ------------------------------------------------------------------ live loop
    def step(self, stats: dict[str, MarketStats], now: float | None = None) -> None:
        """Called every tick with the bulk stats; cheap unless a new hourly bar has closed."""
        if not self.cfg.enabled or not stats:
            return
        now = now or time.time()
        usdt = stats.get("USDTTMN")
        rate = usdt.last if usdt and usdt.last else None
        self._close_due(stats, now, rate)
        bar = int(now // 3600 * 3600)
        if now - bar < 60 or self.j.get("exp_crash_bar") == bar:   # let the bar settle first
            return
        self.j.set("exp_crash_bar", bar)
        self._scan(stats, now, rate)

    def _close_due(self, stats, now, rate) -> None:
        for t in self.j.rows("SELECT * FROM shadow_trades WHERE name=? AND exit_ts IS NULL AND exit_due<=?",
                             (self.name, int(now))):
            st = stats.get(t["symbol"])
            if not st or st.bid <= 0:
                continue
            gross = st.bid * (1 - t["fee_rate"]) / (t["entry_price"] * (1 + t["fee_rate"]))
            if t["quote"] == "TMN":
                if not rate or not t["entry_usdt_tmn"]:
                    continue
                gross *= t["entry_usdt_tmn"] / rate              # measured in dollars
            ret = (gross - 1) * 100
            self.j.x("UPDATE shadow_trades SET exit_ts=?, exit_price=?, exit_usdt_tmn=?, ret_pct=? WHERE id=?",
                     (int(now), st.bid, rate, ret, t["id"]))
            self.j.event("experiment", f"{self.name} {t['symbol']}: paper exit {ret:+.2f}% after "
                                       f"{(now - t['entry_ts']) / 3600:.0f} h")
            self._check_gate()

    def _scan(self, stats, now, rate) -> None:
        c = self.cfg
        open_syms = {r["symbol"] for r in self.j.rows(
            "SELECT symbol FROM shadow_trades WHERE name=? AND exit_ts IS NULL", (self.name,))}
        for sym, st in stats.items():
            q = _quote(sym)
            if not q or sym == "USDTTMN" or sym in open_syms or st.ask <= 0 or st.bid <= 0:
                continue
            vol_usd = st.quote_volume_24h / rate if q == "TMN" and rate else st.quote_volume_24h
            if q == "TMN" and not rate:
                continue
            if vol_usd < c.min_volume_usd or (st.spread_pct or 99) > c.max_spread_pct:
                continue
            # a fall of drop% from ANY close in the last day needs last <= (1-drop) * 24h high,
            # so the many markets that did not crash cost no API call
            if st.high_24h and st.last > st.high_24h * (1 - c.drop_pct / 100):
                continue
            try:
                bars = closed_only(self.ex.candles(sym, "1h", int(now) - (c.lookback_h + 3) * 3600, int(now)),
                                   "1h", now)
            except Exception as e:
                log.info("crash scan %s: %s", sym, e)
                continue
            if len(bars) < c.lookback_h + 1 or now - bars[-1].ts > 2 * 3600:
                continue
            move = (bars[-1].close / bars[-1 - c.lookback_h].close - 1) * 100
            if move > -c.drop_pct:
                continue
            fee = FEES[q]
            self.j.x("INSERT INTO shadow_trades (name, symbol, quote, signal_ts, entry_ts, entry_price, "
                     "entry_spread_pct, entry_usdt_tmn, exit_due, fee_rate, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (self.name, sym, q, bars[-1].ts, int(now), st.ask, st.spread_pct, rate,
                      int(now + c.hold_h * 3600), fee,
                      json.dumps({"move_pct": round(move, 2), "vol_usd": round(vol_usd)})))
            self.j.event("experiment", f"{self.name} {sym}: fell {move:.1f}% in {c.lookback_h} h; "
                                       f"paper buy @ {st.ask:g} (spread {st.spread_pct:.2f}%), "
                                       f"exit in {c.hold_h} h")

    # ------------------------------------------------------------------ scoring
    def scoreboard(self) -> dict:
        rows = self.j.rows("SELECT * FROM shadow_trades WHERE name=? ORDER BY entry_ts", (self.name,))
        closed = [r for r in rows if r["ret_pct"] is not None]
        days: dict[int, list[float]] = {}
        for r in closed:
            days.setdefault(r["signal_ts"] // 86400, []).append(r["ret_pct"])
        day_avg = [statistics.mean(v) for v in days.values()]
        t = None
        if len(day_avg) >= 3:
            sd = statistics.stdev(day_avg)
            t = statistics.mean(day_avg) / (sd / math.sqrt(len(day_avg))) if sd > 0 else None
        c = self.cfg
        out = {
            "name": self.name, "rule": f"buy after a {c.drop_pct:g}% fall in {c.lookback_h} h, sell {c.hold_h} h later",
            "open": len(rows) - len(closed), "closed": len(closed), "days": len(days),
            "avg_pct": round(statistics.mean(r["ret_pct"] for r in closed), 3) if closed else None,
            "day_avg_pct": round(statistics.mean(day_avg), 3) if day_avg else None,
            "win_rate": round(sum(r["ret_pct"] > 0 for r in closed) / len(closed), 3) if closed else None,
            "avg_entry_spread_pct": round(statistics.mean(r["entry_spread_pct"] or 0 for r in rows), 3) if rows else None,
            "t_stat": round(t, 2) if t is not None else None,
            "by_quote": {q: round(statistics.mean(v), 3) for q in ("USDT", "TMN")
                         if (v := [r["ret_pct"] for r in closed if r["quote"] == q])},
            "gate": {"min_trades": c.gate_min_trades, "min_days": c.gate_min_days,
                     "min_day_avg_pct": c.gate_min_day_avg_pct, "min_t": c.gate_min_t},
            "recent": [{k: r[k] for k in ("symbol", "entry_ts", "entry_price", "entry_spread_pct", "exit_ts",
                                          "ret_pct")} for r in rows[-15:]][::-1],
        }
        out["passed"] = bool(len(closed) >= c.gate_min_trades and len(days) >= c.gate_min_days
                             and (out["day_avg_pct"] or 0) >= c.gate_min_day_avg_pct
                             and (t or 0) >= c.gate_min_t)
        return out

    def _check_gate(self) -> None:
        s = self.scoreboard()
        self.j.set("experiment_crash_rebound", s)
        if s["passed"] and not self.j.get("experiment_crash_rebound_passed"):
            self.j.set("experiment_crash_rebound_passed", int(time.time()))
            self.j.event("experiment", f"{self.name} PASSED its paper trial: {s['closed']} trades over "
                                       f"{s['days']} days, {s['day_avg_pct']:+.2f}% per day-average, "
                                       f"t={s['t_stat']}. Ready for a small live allocation.", "warning")
