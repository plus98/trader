"""Recorder for public derivatives and sentiment data. NO trading use.

Binance keeps its futures statistics (open interest, long/short ratios, taker buy/sell ratio) for
only 30 days, so an idea built on them can never be tested later unless we save them ourselves.
This module saves, for the most traded USDT perpetuals:

  every 15 min   funding rate, mark-vs-index basis                (one call for all symbols)
  every hour     open interest, long/short ratios, taker ratio    (15-minute points, four calls per symbol)
  once a day     Fear & Greed, Deribit DVOL (BTC, ETH), MVRV (BTC, ETH)

Everything is public and keyless. It runs in a background thread with its own SQLite file, so a
slow or failing source can never delay trading. First run back-fills what the sources still have.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

FAPI = "https://fapi.binance.com"
STEP = 900                      # 15-minute grid
PAUSE = 0.35                    # /futures/data/* allows 1000 requests per 5 minutes per IP
SCHEMA = """
CREATE TABLE IF NOT EXISTS deriv (
  ts INTEGER, symbol TEXT, funding REAL, basis_pct REAL, mark REAL,
  oi REAL, oi_usd REAL, ls_accounts REAL, ls_top_positions REAL, taker_buy_sell REAL,
  PRIMARY KEY (ts, symbol));
CREATE TABLE IF NOT EXISTS daily (day TEXT, metric TEXT, value REAL, PRIMARY KEY (day, metric));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
# endpoint -> (column, field in the response)
STATS = {
    "/futures/data/openInterestHist": (("oi", "sumOpenInterest"), ("oi_usd", "sumOpenInterestValue")),
    "/futures/data/globalLongShortAccountRatio": (("ls_accounts", "longShortRatio"),),
    "/futures/data/topLongShortPositionRatio": (("ls_top_positions", "longShortRatio"),),
    "/futures/data/takerlongshortRatio": (("taker_buy_sell", "buySellRatio"),),
}


class DerivLog:
    def __init__(self, path: Path | str, max_symbols: int = 40, transport: httpx.BaseTransport | None = None,
                 pause: float = PAUSE):
        self.path, self.max_symbols, self.pause = str(path), max_symbols, pause
        self.transport = transport
        self._busy = threading.Lock()
        self._next_check = 0.0
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    # ------------------------------------------------------------------ entry
    def step(self, bases: set[str] | None = None, now: float | None = None, wait: bool = False) -> bool:
        """Call often; does work only when a 15-minute slot is due. Returns True if a run started."""
        now = now or time.time()
        if now < self._next_check:                   # called every tick: look at the file once a minute
            return False
        self._next_check = now + 60
        with self._db() as db:
            last = float(self._meta(db, "last_run") or 0)
        if now - last < STEP or not self._busy.acquire(blocking=False):
            return False
        t = threading.Thread(target=self._run, args=(set(bases or ()), now), daemon=True, name="derivlog")
        t.start()
        if wait:
            t.join()
        return True

    def _run(self, bases: set[str], now: float) -> None:
        try:
            with httpx.Client(timeout=15, transport=self.transport, headers={"User-Agent": "tradebot/0.1"}) as http, \
                    self._db() as db:
                self._set(db, "last_run", now)
                db.commit()
                syms = self._symbols(http, db, bases, now)
                self._funding(http, db, syms, now)
                if now - float(self._meta(db, "last_stats") or 0) >= 3600:
                    for s in syms:
                        self._stats(http, db, s, now)
                    self._set(db, "last_stats", now)
                if time.strftime("%Y-%m-%d", time.gmtime(now)) != self._meta(db, "last_daily"):
                    self._daily(http, db, now)
                    self._set(db, "last_daily", time.strftime("%Y-%m-%d", time.gmtime(now)))
        except Exception as e:                       # never let the recorder hurt the agent
            log.warning("derivlog run failed: %s", e)
        finally:
            self._busy.release()

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _meta(db, key):
        r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    @staticmethod
    def _set(db, key, value):
        db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, str(value)))

    @staticmethod
    def _get(http, url, **params):
        r = http.get(url, params=params)
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _up(db, ts: int, symbol: str, **cols):
        cols = {k: v for k, v in cols.items() if v is not None}
        if not cols:
            return
        names = ", ".join(cols)
        db.execute(f"INSERT INTO deriv(ts, symbol, {names}) VALUES(?, ?, {', '.join('?' * len(cols))}) "
                   f"ON CONFLICT(ts, symbol) DO UPDATE SET {', '.join(f'{k}=excluded.{k}' for k in cols)}",
                   (ts, symbol, *cols.values()))

    def _symbols(self, http, db, bases: set[str], now: float) -> list[str]:
        """Most traded USDT perpetuals (refreshed daily) plus the coins the agent itself watches."""
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        cached = (self._meta(db, "symbols") or "").split(",")
        if self._meta(db, "symbols_day") != day or not cached[0]:
            try:
                t = [x for x in self._get(http, FAPI + "/fapi/v1/ticker/24hr") if x["symbol"].endswith("USDT")]
                t.sort(key=lambda x: -float(x["quoteVolume"]))
                listed = {x["symbol"] for x in t}
                top = [x["symbol"] for x in t[:self.max_symbols]]
                mine = sorted(b + "USDT" for b in bases if b + "USDT" in listed and b + "USDT" not in top)
                cached = top + mine[:self.max_symbols // 2]
                self._set(db, "symbols", ",".join(cached))
                self._set(db, "symbols_day", day)
            except Exception as e:
                log.info("derivlog symbol list unavailable: %s", e)
        return [s for s in cached if s]

    def _funding(self, http, db, syms: list[str], now: float) -> None:
        try:
            want = set(syms)
            ts = int(now) // STEP * STEP
            for x in self._get(http, FAPI + "/fapi/v1/premiumIndex"):
                if x["symbol"] in want:
                    mark, index = float(x["markPrice"]), float(x["indexPrice"] or 0)
                    self._up(db, ts, x["symbol"], funding=float(x["lastFundingRate"] or 0), mark=mark,
                             basis_pct=round((mark / index - 1) * 100, 5) if index else None)
            db.commit()
        except Exception as e:
            log.info("derivlog funding unavailable: %s", e)

    def _stats(self, http, db, symbol: str, now: float) -> None:
        """Hourly top-up (last 8 points); a symbol seen for the first time is back-filled as far
        as Binance still has it (about 30 days)."""
        new = db.execute("SELECT 1 FROM deriv WHERE symbol=? AND oi IS NOT NULL LIMIT 1", (symbol,)).fetchone() is None
        for path, fields in STATS.items():
            end = None
            for _page in range(7 if new else 1):
                params = {"symbol": symbol, "period": "15m", "limit": 500 if new else 8}
                if end:
                    params["endTime"] = end
                try:
                    rows = self._get(http, FAPI + path, **params)
                except Exception as e:
                    log.info("derivlog %s %s unavailable: %s", symbol, path.rsplit("/", 1)[-1], e)
                    break
                finally:
                    time.sleep(self.pause)
                if not rows:
                    break
                for r in rows:
                    self._up(db, int(r["timestamp"]) // 1000 // STEP * STEP, symbol,
                             **{col: float(r[key]) for col, key in fields if r.get(key) not in (None, "")})
                end = min(int(r["timestamp"]) for r in rows) - 1
                if len(rows) < 500:
                    break
            db.commit()

    def _daily(self, http, db, now: float) -> None:
        first = db.execute("SELECT 1 FROM daily LIMIT 1").fetchone() is None

        def put(day, metric, value):
            db.execute("INSERT OR REPLACE INTO daily(day, metric, value) VALUES(?,?,?)", (day, metric, float(value)))

        def day_of(ts):
            return time.strftime("%Y-%m-%d", time.gmtime(ts))
        try:
            for d in self._get(http, "https://api.alternative.me/fng/", limit=0 if first else 3)["data"]:
                put(day_of(int(d["timestamp"])), "fear_greed", d["value"])
        except Exception as e:
            log.info("derivlog fear&greed unavailable: %s", e)
        for cur in ("BTC", "ETH"):
            try:
                d = self._get(http, "https://www.deribit.com/api/v2/public/get_volatility_index_data", currency=cur,
                              resolution="1D", start_timestamp=int((now - (1000 if first else 4) * 86400) * 1000),
                              end_timestamp=int(now * 1000))["result"]["data"]
                for t, _o, _h, _l, c in d:
                    put(day_of(t / 1000), f"dvol_{cur.lower()}", c)
            except Exception as e:
                log.info("derivlog DVOL %s unavailable: %s", cur, e)
        try:
            d = self._get(http, "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics", assets="btc,eth",
                          metrics="CapMVRVCur", frequency="1d", page_size=10000 if first else 8,
                          paging_from="start" if first else "end")["data"]
            for x in d:
                if x.get("CapMVRVCur"):
                    put(x["time"][:10], f"mvrv_{x['asset']}", x["CapMVRVCur"])
        except Exception as e:
            log.info("derivlog MVRV unavailable: %s", e)
        db.commit()

    # ------------------------------------------------------------------ report
    def summary(self) -> dict:
        with self._db() as db:
            n, syms, first, last = db.execute("SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(ts), MAX(ts) FROM deriv").fetchone()
            daily = dict(db.execute("SELECT metric, COUNT(*) FROM daily GROUP BY metric").fetchall())
        return {"rows": n, "symbols": syms, "first_ts": first, "last_ts": last, "daily_points": daily}
