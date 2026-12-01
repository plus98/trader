"""Research harness: test every idea the same way before it goes near real money.

* ``load_daily``   - Binance public daily candles (long, clean history), cached on disk
* ``simulate``     - daily portfolio simulator: a weights function decides at each close what to
                     hold next day; turnover pays ``cost`` per side
* ``report``       - CAGR, max drawdown, Sharpe, trades/yr, per-year returns
* ``deflated_sharpe`` - Bailey & Lopez de Prado (2014): probability the Sharpe ratio is real
                     after trying ``n_trials`` variants
* ``log_trial``    - every variant tried is recorded (data-mining is counted, not forgotten)
* ``core_weights_fn`` - the live core allocator's rule, for backtests
"""
from __future__ import annotations

import datetime as dt
import json
import math
import statistics
import time
from pathlib import Path
from typing import Callable

import httpx

from .allocator import target_weights, trend_state

DAY = 86400
BINANCE_HOSTS = ("https://api.binance.com", "https://data-api.binance.vision")
# gold: PAXG has the longest clean history on Binance; XAUT trades on Wallex
PROXY = {"XAUTUSDT": "PAXGUSDT"}


# ------------------------------------------------------------------ data
def load_daily(symbol: str, start: str = "2019-09-01", cache_dir: Path = Path("data/research_cache"),
               transport: httpx.BaseTransport | None = None, max_age_h: float = 12) -> dict[int, float]:
    """{day_number: close} for CLOSED daily candles. day_number = unix_ts // 86400."""
    src = PROXY.get(symbol, symbol)
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / f"{src}_1d.json"
    cached = json.loads(f.read_text()) if f.exists() else {}
    data = {int(k): v for k, v in cached.get("closes", {}).items()}
    if data and time.time() - cached.get("fetched", 0) < max_age_h * 3600:
        return data
    begin = (max(data) + 1) * DAY * 1000 if data else int(
        dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    client = httpx.Client(timeout=30, transport=transport)
    for host in BINANCE_HOSTS:
        try:
            t, rows = begin, []
            while True:
                r = client.get(f"{host}/api/v3/klines",
                               params={"symbol": src, "interval": "1d", "startTime": t, "limit": 1000})
                page = r.json()
                if not isinstance(page, list) or not page:
                    break
                rows += page
                if len(page) < 1000:
                    break
                t = page[-1][0] + 1
            now_day = int(time.time()) // DAY
            for k in rows:
                d = int(k[0]) // 1000 // DAY
                if d < now_day:                     # drop the still-forming candle
                    data[d] = float(k[4])
            f.write_text(json.dumps({"symbol": src, "fetched": time.time(),
                                     "closes": {str(k): v for k, v in sorted(data.items())}}))
            return data
        except (httpx.HTTPError, ValueError):
            continue
    if data:
        return data
    raise RuntimeError(f"no daily data for {src}")


def align(series: dict[str, dict[int, float]]) -> tuple[list[int], dict[str, list[float | None]]]:
    days = sorted(set().union(*[set(s) for s in series.values()]))
    return days, {k: [s.get(d) for d in days] for k, s in series.items()}


# ------------------------------------------------------------ simulator
WeightsFn = Callable[[int, dict[str, float]], dict[str, float]]


def simulate(days: list[int], closes: dict[str, list[float | None]], weights_fn: WeightsFn,
             cost: float, start: int = 0, end: int | None = None) -> dict:
    """Decide at close i, earn close i -> i+1. Returns curve, trades and turnover."""
    def ret(c, i):
        a, b = closes[c][i - 1], closes[c][i]
        return (b / a - 1) if a and b else 0.0
    eq, w, curve, trades, turnover = 1.0, {}, [], 0, 0.0
    end = len(days) if end is None else end
    for i in range(max(start, 1), end - 1):
        nw = weights_fn(i, w)
        changed = [c for c in set(nw) | set(w) if abs(nw.get(c, 0) - w.get(c, 0)) > 1e-9]
        if changed:
            t = sum(abs(nw.get(c, 0) - w.get(c, 0)) for c in changed)
            eq *= 1 - cost * t
            turnover += t
            trades += len(changed)
        r = sum(x * ret(c, i + 1) for c, x in nw.items())
        eq *= 1 + r
        w = {c: x * (1 + ret(c, i + 1)) / (1 + r) for c, x in nw.items()} if r > -1 else {}
        curve.append((days[i + 1], eq))
    return {"curve": curve, "trades": trades, "turnover": turnover}


def report(sim: dict) -> dict:
    curve = sim["curve"]
    if len(curve) < 3:
        return {}
    yrs = (curve[-1][0] - curve[0][0]) / 365.25
    cagr = curve[-1][1] ** (1 / yrs) - 1 if curve[-1][1] > 0 else -1.0
    peak, mdd = 0.0, 0.0
    for _, e in curve:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    rs = [curve[k][1] / curve[k - 1][1] - 1 for k in range(1, len(curve))]
    mu, sd = statistics.fmean(rs), statistics.pstdev(rs)
    prev, out_years, by = 1.0, {}, {}
    for d, e in curve:
        by[dt.date.fromordinal(719163 + d).year] = e
    for y in sorted(by):
        out_years[y] = round((by[y] / prev - 1) * 100, 1)
        prev = by[y]
    return {"cagr_pct": round(cagr * 100, 1), "max_dd_pct": round(mdd * 100, 1),
            "sharpe": round(mu / sd * math.sqrt(365), 2) if sd else 0.0,
            "trades_per_year": round(sim["trades"] / yrs, 1), "years": out_years,
            "daily_returns": rs}


# ---------------------------------------------------- overfitting control
def deflated_sharpe(returns: list[float], n_trials: int, trial_sharpes: list[float] | None = None) -> float:
    """Probability that the (per-period) Sharpe ratio exceeds what the best of ``n_trials``
    random strategies would show. > 0.95 = convincing; ~0.5 = indistinguishable from luck."""
    n = len(returns)
    if n < 10:
        return 0.0
    mu, sd = statistics.fmean(returns), statistics.pstdev(returns)
    if sd == 0:
        return 0.0
    sr = mu / sd
    skew = sum((r - mu) ** 3 for r in returns) / n / sd ** 3
    kurt = sum((r - mu) ** 4 for r in returns) / n / sd ** 4
    norm = statistics.NormalDist()
    if trial_sharpes and len(trial_sharpes) > 1:
        var_sr = statistics.pvariance(trial_sharpes)
    else:
        var_sr = (1 - skew * sr + (kurt - 1) / 4 * sr ** 2) / (n - 1)
    euler = 0.5772156649
    trials = max(n_trials, 1)
    sr0 = 0.0
    if trials > 1:
        sr0 = math.sqrt(var_sr) * ((1 - euler) * norm.inv_cdf(1 - 1 / trials)
                                   + euler * norm.inv_cdf(1 - 1 / (trials * math.e)))
    denom = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr ** 2, 1e-12))
    return round(norm.cdf((sr - sr0) * math.sqrt(n - 1) / denom), 4)


def log_trial(store, name: str, params: dict, rep: dict, cost: float) -> None:
    store.x("""CREATE TABLE IF NOT EXISTS research_trials (id INTEGER PRIMARY KEY, ts INTEGER, name TEXT,
               params TEXT, cost REAL, cagr REAL, max_dd REAL, sharpe REAL, trades_yr REAL)""")
    store.x("INSERT INTO research_trials(ts,name,params,cost,cagr,max_dd,sharpe,trades_yr) VALUES(?,?,?,?,?,?,?,?)",
            (int(time.time()), name, json.dumps(params, sort_keys=True), cost, rep.get("cagr_pct"),
             rep.get("max_dd_pct"), rep.get("sharpe"), rep.get("trades_per_year")))


def trial_count(store, name: str) -> int:
    store.x("""CREATE TABLE IF NOT EXISTS research_trials (id INTEGER PRIMARY KEY, ts INTEGER, name TEXT,
               params TEXT, cost REAL, cagr REAL, max_dd REAL, sharpe REAL, trades_yr REAL)""")
    return store.rows("SELECT COUNT(DISTINCT params) n FROM research_trials WHERE name=?", (name,))[0]["n"]


# --------------------------------------------------------- strategies
def core_weights_fn(closes: dict[str, list[float | None]], weights: dict[str, float], sma_n: int,
                    band: float, drift: float) -> WeightsFn:
    """The live core rule, day by day (same allocator functions the engine uses)."""
    state: dict[str, bool | None] = {}
    hist: dict[str, list[float]] = {s: [] for s in weights}

    def fn(i: int, w: dict[str, float]) -> dict[str, float]:
        for s in weights:
            c = closes[s][i]
            if c is None:
                state[s] = None
                continue
            hist[s].append(c)
            h = hist[s][-sma_n:]
            hist[s] = h
            state[s] = trend_state(h, sma_n, band, state.get(s))
        tgt = target_weights(state, weights)
        if set(tgt) == set(w) and all(abs(w[s] - tgt[s]) <= drift for s in tgt):
            return w
        return tgt
    return fn


def lookahead_ok(signal_at: Callable[[list[float], int], object], closes: list[float], checks: int = 25) -> bool:
    """``signal_at(data, i)`` must give the same answer whether ``data`` is the full history or
    history cut right after day i. A difference means the signal peeks at the future."""
    n = len(closes)
    step = max(1, (n // 2) // checks)
    idx = [i for i in range(n // 2, n, step)][:checks]
    return all(signal_at(closes, i) == signal_at(closes[: i + 1], i) for i in idx)
