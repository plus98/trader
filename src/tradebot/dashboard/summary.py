"""Data for the simple (Persian) dashboard: capital over time, what the agents did, and the effect.

Works across several agents (one journal per exchange) and converts every amount into the unit the
viewer picks (USDT or Toman) at the USDT/Toman rate of THAT moment, so both views are exact.
"""
from __future__ import annotations

import bisect
import json
import time
from dataclasses import dataclass

from ..journal import Journal

RANGES = {"1d": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}
BUCKET = {"1d": 300, "7d": 1800, "30d": 7200, "all": 21600}
QUOTES = ("USDT", "TMN")


@dataclass
class Agent:
    id: str
    name: str
    journal: Journal


def _base_of(symbol: str) -> str:
    for q in QUOTES:
        if symbol.endswith(q):
            return symbol[: -len(q)]
    return symbol


def _quote_of(symbol: str) -> str:
    return next((q for q in QUOTES if symbol.endswith(q)), "USDT")


class _Rates:
    """USDT/TMN rate and account unit at any moment, from the agent's equity history."""

    def __init__(self, j: Journal):
        rows = j.rows("SELECT ts, usdt_tmn, unit FROM equity WHERE usdt_tmn IS NOT NULL ORDER BY ts")
        self.ts = [r["ts"] for r in rows]
        self.rate = [r["usdt_tmn"] for r in rows]
        self.unit = [r["unit"] or "TMN" for r in rows]

    def at(self, ts: int) -> tuple[float | None, str]:
        if not self.ts:
            return None, "TMN"
        i = min(max(bisect.bisect_right(self.ts, ts) - 1, 0), len(self.ts) - 1)
        return self.rate[i], self.unit[i]


def convert(value: float, frm: str, to: str, rate: float | None) -> float | None:
    if value is None:
        return None
    if frm == to:
        return value
    if not rate:
        return None
    return value / rate if (frm, to) == ("TMN", "USDT") else value * rate


def llm_usage(j: Journal, since: int = 0, until: int | None = None) -> dict:
    """What the Claude calls would cost at API prices (the subscription covers them; this is the
    money you would spend without it). Totals, per purpose and per UTC day."""
    until = until or int(time.time()) + 1
    w, a = "ts >= ? AND ts < ?", (since, until)
    t = j.rows(f"""SELECT COUNT(*) calls, COALESCE(SUM(ok),0) ok, COALESCE(SUM(input_tokens),0) input_tokens,
                   COALESCE(SUM(output_tokens),0) output_tokens, COALESCE(SUM(api_equivalent_usd),0) cost_usd,
                   COALESCE(SUM(duration_ms),0) duration_ms, MIN(ts) first_ts FROM llm_calls WHERE {w}""", a)[0]
    t["failed"] = t["calls"] - t["ok"]
    t["by_purpose"] = j.rows(f"""SELECT purpose, COUNT(*) calls, COALESCE(SUM(api_equivalent_usd),0) cost_usd
                                FROM llm_calls WHERE {w} GROUP BY purpose ORDER BY cost_usd DESC""", a)
    t["by_day"] = j.rows(f"""SELECT date(ts, 'unixepoch') day, COUNT(*) calls,
                            COALESCE(SUM(api_equivalent_usd),0) cost_usd FROM llm_calls WHERE {w}
                            GROUP BY day ORDER BY day""", a)
    t["models"] = [r["model"] for r in j.rows(f"SELECT DISTINCT model FROM llm_calls WHERE {w}", a)]
    return t


EVENT_KINDS = ("engine", "trade", "core", "universe", "sweep", "experiment", "exchange", "learning",
               "signals", "macro", "portfolio", "migration")


def summary(agents: list[Agent], agent: str = "all", market: str = "all", unit: str = "usdt",
            range_: str = "7d", now: float | None = None) -> dict:
    now = now or time.time()
    unit = "TMN" if unit.lower() in ("tmn", "toman") else "USDT"
    span = RANGES.get(range_, RANGES["7d"])
    since = int(now - span) if span else 0
    bucket = BUCKET.get(range_, 1800)
    chosen = [a for a in agents if agent in ("all", a.id)]
    market = market.upper()

    series: dict[str, dict[int, float]] = {}
    activity, holdings, agent_rows = [], [], []
    stats = {"buys": 0, "sells": 0, "realized": 0.0, "fees": 0.0, "converts": 0}
    btc_points: list[tuple[int, float, float]] = []      # (ts, btc_usdt, usdt_tmn)
    markets: set[str] = set()

    for a in agents:
        j = a.journal
        status = j.get("status") or {}
        rates = _Rates(j)
        last = j.rows("SELECT COALESCE(account, equity) v, usdt_tmn, unit FROM equity ORDER BY ts DESC LIMIT 1")
        cap = None
        if last:
            cap = convert(last[0]["v"], last[0]["unit"] or "TMN", unit, last[0]["usdt_tmn"])
        core = j.get("core_status") or {}
        uni = status.get("universe") or {}
        agent_rows.append({"id": a.id, "name": a.name, "capital": cap, "last_seen": status.get("ts"),
                           "alive": bool(status.get("ts")) and now - status["ts"] < 300,
                           "paused": bool(status.get("killed")), "mode": status.get("mode"),
                           "exchange": status.get("exchange"), "quote": status.get("quote"),
                           "markets_tracked": uni.get("tracked"), "markets_eligible": uni.get("eligible"),
                           "trends": {_base_of(k): v for k, v in (core.get("states") or {}).items()},
                           "drawdown_pct": status.get("drawdown_pct")})
        last_h = j.rows("SELECT MAX(ts) t FROM holdings")[0]["t"]
        if last_h:                     # held at a meaningful value (dust is left out of the filter)
            rate, u = rates.at(last_h)
            for r in j.rows("SELECT asset, value FROM holdings WHERE ts=?", (last_h,)):
                usd = convert(r["value"], u, "USDT", rate)
                if usd and usd >= 1:
                    markets.add(r["asset"])
        for r in j.rows("SELECT DISTINCT symbol FROM fills"):
            markets.add(_base_of(r["symbol"]))
        for sym in ((j.get("core_status") or {}).get("states") or {}):
            markets.add(_base_of(sym))
        if a not in chosen:
            continue

        # ---------------------------------------------------------- capital series
        pts: dict[int, float] = {}
        if market == "ALL":
            for r in j.rows("SELECT ts, COALESCE(account, equity) v, usdt_tmn, unit, btc_usdt FROM equity "
                            "WHERE ts >= ? ORDER BY ts", (since,)):
                v = convert(r["v"], r["unit"] or "TMN", unit, r["usdt_tmn"])
                if v is not None:
                    pts[r["ts"] - r["ts"] % bucket] = v
                if r["btc_usdt"] and r["usdt_tmn"]:
                    btc_points.append((r["ts"], r["btc_usdt"], r["usdt_tmn"]))
        else:
            for r in j.rows("SELECT ts, value FROM holdings WHERE asset=? AND ts >= ? ORDER BY ts", (market, since)):
                rate, u = rates.at(r["ts"])
                v = convert(r["value"], u, unit, rate)
                if v is not None:
                    pts[r["ts"] - r["ts"] % bucket] = v
        series[a.id] = pts

        # ---------------------------------------------------------- activity
        trades = j.rows("SELECT symbol, closed_at, pnl FROM closed_trades WHERE closed_at >= ?", (since - 600,))
        for f in j.rows("SELECT * FROM fills WHERE ts >= ? ORDER BY ts", (since,)):
            base = _base_of(f["symbol"])
            if market != "ALL" and base != market:
                continue
            q = _quote_of(f["symbol"])
            rate, _ = rates.at(f["ts"])
            amount = convert(f["qty"] * f["price"], q, unit, rate)
            fee = convert(f["fee"] or 0.0, q, unit, rate) or 0.0
            kind = "convert" if f["kind"] == "sweep" else ("buy" if f["side"] == "BUY" else "sell")
            effect = None
            if kind == "sell":
                m = [t for t in trades if t["symbol"] == f["symbol"] and abs(t["closed_at"] - f["ts"]) <= 120]
                if m:
                    effect = convert(m[0]["pnl"], q, unit, rate)
                    stats["realized"] += effect or 0.0
            stats["fees"] += fee
            if kind == "convert":
                stats["converts"] += 1
            else:
                stats["buys" if kind == "buy" else "sells"] += 1
            activity.append({"ts": f["ts"], "agent": a.id, "kind": kind, "market": base, "symbol": f["symbol"],
                             "qty": f["qty"], "price": f["price"], "price_unit": q, "amount": amount, "fee": fee,
                             "effect": effect, "strategy": "core" if f["kind"] == "core" else
                             ("convert" if kind == "convert" else "satellite"), "reason": f["reason"]})
        for e in j.rows("SELECT ts, kind, message FROM events WHERE ts >= ? AND kind IN ('core') ORDER BY ts", (since,)):
            msg = e["message"]
            sym = msg.split(":", 1)[0].strip()
            base = _base_of(sym)
            if market != "ALL" and base != market:
                continue
            if "trend ON" in msg or "trend OFF" in msg:
                activity.append({"ts": e["ts"], "agent": a.id, "kind": "trend_on" if "trend ON" in msg else "trend_off",
                                 "market": base, "symbol": sym, "detail": msg.split(":", 1)[-1].strip()})
            elif "backstop stop" in msg:
                activity.append({"ts": e["ts"], "agent": a.id, "kind": "stop", "market": base, "symbol": sym})
        for d in j.rows("SELECT ts, symbol, outcome, review FROM decisions WHERE ts >= ? AND outcome='vetoed'", (since,)):
            base = _base_of(d["symbol"])
            if market != "ALL" and base != market:
                continue
            rv = json.loads(d["review"]) if d["review"] else {}
            activity.append({"ts": d["ts"], "agent": a.id, "kind": "skipped", "market": base, "symbol": d["symbol"],
                             "detail": (rv.get("reasoning") or "")[:220], "confidence": rv.get("confidence")})

        # ---------------------------------------------------------- holdings now
        if last_h:
            rate, u = rates.at(last_h)
            for r in j.rows("SELECT asset, qty, value FROM holdings WHERE ts=? ORDER BY value DESC", (last_h,)):
                if market != "ALL" and r["asset"] != market:
                    continue
                v = convert(r["value"], u, unit, rate)
                if v is not None and (v > (0.5 if unit == "USDT" else 150_000) or market != "ALL"):
                    holdings.append({"agent": a.id, "asset": r["asset"], "qty": r["qty"], "value": v})

    # ---------------------------------------------------------- Claude cost and recent events
    llm = {"calls": 0, "ok": 0, "failed": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
    first_ts = None
    purposes: dict[str, dict] = {}
    events = []
    for a in chosen:
        u = llm_usage(a.journal, since)
        for k in llm:
            llm[k] += u[k]
        if u["first_ts"]:
            first_ts = min(first_ts or u["first_ts"], u["first_ts"])
        for p in u["by_purpose"]:
            d = purposes.setdefault(p["purpose"], {"purpose": p["purpose"], "calls": 0, "cost_usd": 0.0})
            d["calls"] += p["calls"]
            d["cost_usd"] += p["cost_usd"]
        marks = ",".join("?" * len(EVENT_KINDS))
        events += [{**e, "agent": a.id} for e in a.journal.rows(
            f"SELECT ts, level, kind, message FROM events WHERE kind IN ({marks}) ORDER BY id DESC LIMIT 8",
            EVENT_KINDS)]
    latest_rate = next((r for a in chosen for r in [a.journal.rows(
        "SELECT usdt_tmn FROM equity WHERE usdt_tmn IS NOT NULL ORDER BY ts DESC LIMIT 1")] if r), None)
    rate_now = latest_rate[0]["usdt_tmn"] if latest_rate else None
    llm["cost"] = convert(llm["cost_usd"], "USDT", unit, rate_now)      # USD ~ USDT
    llm["by_purpose"] = sorted(({**p, "cost": convert(p["cost_usd"], "USDT", unit, rate_now)}
                                for p in purposes.values()), key=lambda p: -p["cost_usd"])
    # average over the time actually covered by records, not the whole window
    days = max((now - max(since, first_ts)) / 86400, 1.0) if first_ts else None
    llm["per_day_usd"] = llm["cost_usd"] / days if days else None
    llm["per_day"] = convert(llm["per_day_usd"], "USDT", unit, rate_now) if days else None
    events.sort(key=lambda e: e["ts"], reverse=True)

    # ---------------------------------------------------------- combine agents
    keys = sorted(set().union(*[set(s) for s in series.values()])) if series else []
    lastv: dict[str, float] = {}
    combined = []
    for k in keys:
        for aid, s in series.items():
            if k in s:
                lastv[aid] = s[k]
        if lastv:
            combined.append([k, round(sum(lastv.values()), 6)])
    first_v = combined[0][1] if combined else None
    last_v = combined[-1][1] if combined else None
    bench = []
    if market == "ALL" and btc_points and first_v:
        btc_points.sort()
        t0, b0, r0 = btc_points[0]
        seen = set()
        for ts, b, r in btc_points:
            k = ts - ts % bucket
            if k in seen:
                continue
            seen.add(k)
            growth = (b / b0) * ((r / r0) if unit == "TMN" else 1.0)
            bench.append([k, round(first_v * growth, 6)])
    activity.sort(key=lambda x: x["ts"], reverse=True)
    held_assets = sorted(markets - {"USDT", "TMN"})
    return {
        "now": int(now), "unit": unit, "range": range_, "agent": agent, "market": market,
        "agents": agent_rows, "markets": held_assets,
        "capital": {"points": combined, "start": first_v, "end": last_v,
                    "change": (last_v - first_v) if first_v is not None else None,
                    "change_pct": ((last_v / first_v - 1) * 100) if first_v else None,
                    "benchmark_hold_btc": bench},
        "stats": {**{k: (round(v, 6) if isinstance(v, float) else v) for k, v in stats.items()},
                  "trades": stats["buys"] + stats["sells"]},
        "activity": activity[:60], "holdings": holdings, "llm": llm, "events": events[:8],
        "core": [{"agent": a.id, **(a.journal.get("core_status") or {})} for a in chosen if a.journal.get("core_status")],
    }
