"""Paper-only experiments that run next to the live agent on real prices, never with real orders.

A rule that looked good on a short backtest goes here first. It records what it WOULD have done
at the live ask/bid of that moment (so spreads at signal time are real, not assumed), and it earns
a place in live trading only by passing a gate fixed before any paper result was seen.

crash_rebound: after a market falls >= ``drop_pct`` over ``lookback_h`` closed hourly bars, buy
at the ask and sell at the bid ``hold_h`` hours later. Backtest (Wallex, Oct-Nov 2026, hourly,
fees and spreads included): +8%/trade (+4% averaged per day) but only 18 distinct crash days,
one of which (2026-11-10) carried a third of the trades. Too thin to trade, worth measuring.

gap_rebound: when a coin on Wallex trades ``gap_pct`` below its usual (72 h median) gap to the
Binance price, buy at the ask; sell at the bid once the gap is back to normal or after
``max_hold_h``. Backtest (same window, 27 coins): +0.5%/trade over 52 distinct days (t=3.1),
positive in both halves but weaker in the second (+1.05% then +0.10%).
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import time

import httpx

from .config import CrashReboundCfg, GapReboundCfg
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
BINANCE_TICKER = ("https://data-api.binance.vision/api/v3/ticker/price",
                  "https://api.binance.com/api/v3/ticker/price")


def _quote(symbol: str) -> str | None:
    return "USDT" if symbol.endswith("USDT") else "TMN" if symbol.endswith("TMN") else None


def binance_prices() -> dict[str, float]:
    """Last price of every Binance USDT pair, keyed by base asset (one public request)."""
    for url in BINANCE_TICKER:
        try:
            r = httpx.get(url, timeout=10)
            r.raise_for_status()
            return {x["symbol"][:-4]: float(x["price"]) for x in r.json()
                    if x["symbol"].endswith("USDT") and float(x["price"]) > 0}
        except Exception as e:
            log.info("binance ticker %s: %s", url, e)
    return {}


class Shadow:
    """Common bookkeeping: paper entries/exits at live prices, scoring and the gate."""
    name = "shadow"

    def __init__(self, journal: Journal, data_ex, cfg):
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
        for t in self.open_trades():
            if t["exit_due"] <= now:
                self._close(t, stats, now, rate, "time")
        bar = int(now // 3600 * 3600)
        key = f"exp_{self.name}_bar"
        if now - bar < 60 or self.j.get(key) == bar:      # let the bar settle first
            return
        self.j.set(key, bar)
        self.scan(stats, now, rate)

    def scan(self, stats, now, rate) -> None:
        raise NotImplementedError

    def open_trades(self) -> list[dict]:
        return self.j.rows("SELECT * FROM shadow_trades WHERE name=? AND exit_ts IS NULL", (self.name,))

    def candidates(self, stats, rate):
        """Liquid, quoted markets: (symbol, quote, stats, 24h volume in USD)."""
        c = self.cfg
        for sym, st in stats.items():
            q = _quote(sym)
            if not q or sym == "USDTTMN" or st.ask <= 0 or st.bid <= 0 or (q == "TMN" and not rate):
                continue
            vol_usd = st.quote_volume_24h / rate if q == "TMN" else st.quote_volume_24h
            if vol_usd >= c.min_volume_usd and (st.spread_pct or 99) <= c.max_spread_pct:
                yield sym, q, st, vol_usd

    def _open(self, sym, q, st, rate, signal_ts, now, hold_h, detail: dict, why: str) -> None:
        self.j.x("INSERT INTO shadow_trades (name, symbol, quote, signal_ts, entry_ts, entry_price, "
                 "entry_spread_pct, entry_usdt_tmn, exit_due, fee_rate, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (self.name, sym, q, int(signal_ts), int(now), st.ask, st.spread_pct, rate,
                  int(now + hold_h * 3600), FEES[q], json.dumps(detail)))
        self.j.event("experiment", f"{self.name} {sym}: {why}; paper buy @ {st.ask:g} "
                                   f"(spread {st.spread_pct:.2f}%)")

    def _close(self, t, stats, now, rate, why: str) -> None:
        st = stats.get(t["symbol"])
        if not st or st.bid <= 0:
            return
        gross = st.bid * (1 - t["fee_rate"]) / (t["entry_price"] * (1 + t["fee_rate"]))
        if t["quote"] == "TMN":
            if not rate or not t["entry_usdt_tmn"]:
                return
            gross *= t["entry_usdt_tmn"] / rate              # measured in dollars
        ret = (gross - 1) * 100
        self.j.x("UPDATE shadow_trades SET exit_ts=?, exit_price=?, exit_usdt_tmn=?, ret_pct=? WHERE id=?",
                 (int(now), st.bid, rate, ret, t["id"]))
        self.j.event("experiment", f"{self.name} {t['symbol']}: paper exit {ret:+.2f}% after "
                                   f"{(now - t['entry_ts']) / 3600:.0f} h ({why})")
        self._check_gate()

    # ------------------------------------------------------------------ scoring
    def rule(self) -> str:
        return self.name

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
            "name": self.name, "rule": self.rule(),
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
        self.j.set(f"experiment_{self.name}", s)
        if s["passed"] and not self.j.get(f"experiment_{self.name}_passed"):
            self.j.set(f"experiment_{self.name}_passed", int(time.time()))
            self.j.event("experiment", f"{self.name} PASSED its paper trial: {s['closed']} trades over "
                                       f"{s['days']} days, {s['day_avg_pct']:+.2f}% per day-average, "
                                       f"t={s['t_stat']}. Ready for a small live allocation.", "warning")


class CrashRebound(Shadow):
    name = "crash_rebound"

    def rule(self) -> str:
        c = self.cfg
        return f"buy after a {c.drop_pct:g}% fall in {c.lookback_h} h, sell {c.hold_h} h later"

    def scan(self, stats, now, rate) -> None:
        c: CrashReboundCfg = self.cfg
        held = {t["symbol"] for t in self.open_trades()}
        for sym, q, st, vol_usd in self.candidates(stats, rate):
            if sym in held:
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
            if move <= -c.drop_pct:
                self._open(sym, q, st, rate, bars[-1].ts, now, c.hold_h,
                           {"move_pct": round(move, 2), "vol_usd": round(vol_usd)},
                           f"fell {move:.1f}% in {c.lookback_h} h, exit in {c.hold_h} h")


class GapRebound(Shadow):
    name = "gap_rebound"

    def __init__(self, journal: Journal, data_ex, cfg: GapReboundCfg, ref_prices=binance_prices):
        super().__init__(journal, data_ex, cfg)
        self.ref_prices = ref_prices

    def rule(self) -> str:
        c = self.cfg
        return (f"buy when Wallex is {c.gap_pct:g}% cheaper than usual vs Binance, "
                f"sell when the gap closes or after {c.max_hold_h} h")

    def scan(self, stats, now, rate) -> None:
        c: GapReboundCfg = self.cfg
        ref = self.ref_prices()
        if not ref:
            return
        hist: dict[str, list[float]] = self.j.get("exp_gap_hist", {}) or {}
        open_by_sym = {t["symbol"]: t for t in self.open_trades()}
        liquid = {sym: vol for sym, _, _, vol in self.candidates(stats, rate)}
        seen = set()
        # history is kept for every market (a dislocation often widens the spread for a while);
        # only entries need the market to be liquid right now
        for sym, st in stats.items():
            q = _quote(sym)
            if not q or sym == "USDTTMN" or (q == "TMN" and not rate):
                continue
            base = sym[: -len(q)]
            if base not in ref or st.last <= 0:
                continue
            gap = (st.last / (ref[base] * (rate if q == "TMN" else 1.0)) - 1) * 100
            h = hist.get(sym, [])
            seen.add(sym)
            if len(h) >= c.lookback_h // 2:
                med = statistics.median(h)
                dev = gap - med
                t = open_by_sym.get(sym)
                vol_usd = liquid.get(sym)
                if t and dev >= -c.exit_dev_pct:
                    self._close(t, stats, now, rate, f"gap back to normal ({dev:+.2f}%)")
                elif not t and vol_usd is not None and dev <= -c.gap_pct:
                    self._open(sym, q, st, rate, now, now, c.max_hold_h,
                               {"gap_pct": round(gap, 3), "usual_gap_pct": round(med, 3),
                                "vol_usd": round(vol_usd)},
                               f"{-dev:.1f}% cheaper than its usual gap to Binance")
            hist[sym] = (h + [round(gap, 4)])[-c.lookback_h:]
        self.j.set("exp_gap_hist", {s: v for s, v in hist.items() if s in seen})
