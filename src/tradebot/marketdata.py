"""External reference prices (free-market USD, gold, coins...) from nerkh.io.

The user's plan allows a handful of calls per day, so this module is built around a HARD quota:
  * at most ``max_calls_per_day`` calls in any rolling 24 h window (default 6), counted in a
    shared SQLite file so paper, live and CLI processes all draw from the same budget;
  * a slot is reserved (BEGIN IMMEDIATE) before the HTTP call, and failed calls count too;
  * one call fetches everything (``/v2/prices/json/all``), so 6/day = one refresh every 4 h;
  * a 460 QuotaExceeded answer blocks further calls for 24 h.
Docs: https://docs.nerkh.io (OpenAPI 3.2.0). Currency prices are in Toman.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import httpx

from .journal import Journal

log = logging.getLogger(__name__)

URL = "https://api.nerkh.io/v2/prices/json/all"
FALLBACK_URLS = ("https://apilb1.nerkh.io/v2/prices/json/all",)
DAY = 86400

# symbols shown on the dashboard, in order
HEADLINE = ["USD", "EUR", "AED", "GOLD18K", "MESGHAL", "SEKE_EMAMI", "SEKE_BAHAR", "OUNCE",
            "OUNCE_SILVER", "USDT", "BTC"]


def flatten_prices(payload) -> dict[str, dict]:
    """Collect every object that has a ``current`` price, keyed by its symbol, wherever it sits
    in the response (V2 nests them under data.prices[.group])."""
    out: dict[str, dict] = {}

    def walk(node, key, group):
        if isinstance(node, dict):
            if "current" in node and key:
                try:
                    out[key] = {"price": float(str(node["current"]).replace(",", "")),
                                "change_24h_pct": node.get("ch_24h_percent"),
                                "update": node.get("update"), "group": group}
                except ValueError:
                    pass
                return
            for k, v in node.items():
                walk(v, k, key if key not in (None, "data", "prices") else group)
        elif isinstance(node, list):
            for v in node:
                walk(v, key, group)

    walk(payload, None, None)
    return out


class NerkhClient:
    provider = "nerkh"

    def __init__(self, store: Journal, token: str | None = None, max_calls_per_day: int = 6,
                 transport: httpx.BaseTransport | None = None):
        self.store = store
        self.token = token if token is not None else os.environ.get("NERKH_API_TOKEN")
        self.max_calls = max_calls_per_day
        self.http = httpx.Client(timeout=20, transport=transport,
                                 headers={"User-Agent": "tradebot/0.1", "Accept": "application/json"})

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    @property
    def min_interval(self) -> float:
        return DAY / max(self.max_calls, 1)

    def calls_last_24h(self, now: float | None = None) -> int:
        now = now or time.time()
        return self.store.rows("SELECT COUNT(*) n FROM api_calls WHERE provider=? AND ts>?",
                               (self.provider, int(now - DAY)))[0]["n"]

    def blocked_until(self) -> float:
        return float(self.store.get("nerkh_blocked_until", 0))

    def due(self, now: float | None = None) -> bool:
        """True when a scheduled refresh should run (spread evenly over the day)."""
        now = now or time.time()
        if not self.enabled or now < self.blocked_until():
            return False
        last = self.store.rows("SELECT MAX(ts) t FROM api_calls WHERE provider=?", (self.provider,))[0]["t"]
        return (last is None or now - last >= self.min_interval) and self.calls_last_24h(now) < self.max_calls

    def _reserve(self, now: float) -> int | None:
        with self.store._lock:
            db = self.store.db
            db.execute("BEGIN IMMEDIATE")
            try:
                n = db.execute("SELECT COUNT(*) FROM api_calls WHERE provider=? AND ts>?",
                               (self.provider, int(now - DAY))).fetchone()[0]
                if n >= self.max_calls:
                    db.execute("ROLLBACK")
                    return None
                cur = db.execute("INSERT INTO api_calls(ts, provider, ok, status) VALUES(?,?,NULL,NULL)",
                                 (int(now), self.provider))
                db.execute("COMMIT")
                return cur.lastrowid
            except Exception:
                db.execute("ROLLBACK")
                raise

    def refresh(self, now: float | None = None) -> dict | None:
        """One API call (if the quota allows). Returns the flattened prices or None."""
        now = now or time.time()
        if not self.enabled:
            return None
        if now < self.blocked_until():
            log.info("nerkh: blocked after quota error until %s", time.ctime(self.blocked_until()))
            return None
        slot = self._reserve(now)
        if slot is None:
            log.info("nerkh: daily quota (%d) used, skipping", self.max_calls)
            return None
        status, prices = None, None
        try:
            for url in (URL, *FALLBACK_URLS):
                try:
                    r = self.http.get(url, headers={"Authorization": f"Bearer {self.token}"})
                except httpx.TransportError as e:
                    log.warning("nerkh %s unreachable: %s", url, e)
                    continue
                status = r.status_code
                break
            if status == 200:
                payload = r.json()
                prices = flatten_prices(payload)
                self._save(now, prices, payload)
            elif status == 460:
                self.store.set("nerkh_blocked_until", now + DAY)
                self.store.event("rates", "nerkh.io quota exhausted (460); paused for 24 h", "warning")
            elif status is not None:
                self.store.event("rates", f"nerkh.io answered HTTP {status}", "warning")
        finally:
            self.store.x("UPDATE api_calls SET ok=?, status=? WHERE id=?",
                         (int(prices is not None), status, slot))
        return prices

    def _save(self, now: float, prices: dict, payload) -> None:
        for sym, p in prices.items():
            self.store.x("INSERT INTO fx_rates(ts, source, symbol, grp, price, change_24h_pct, src_update) "
                         "VALUES(?,?,?,?,?,?,?)", (int(now), self.provider, sym, p.get("group"),
                                                    p["price"], p.get("change_24h_pct"), p.get("update")))
        self.store.set("nerkh_latest", {"ts": int(now), "prices": prices})
        self.store.set("nerkh_raw_sample", json.dumps(payload, ensure_ascii=False)[:20000])
        self.store.event("rates", f"nerkh.io: {len(prices)} prices refreshed "
                                  f"(USD {prices.get('USD', {}).get('price', '–')})")


def shared_store(data_dir: str | Path) -> Journal:
    """A store shared by every mode/process (paper, live, CLI) for quota and reference prices."""
    p = Path(data_dir)
    p.mkdir(parents=True, exist_ok=True)
    return Journal(p / "shared.db")


def usd_rate_series(store: Journal) -> list[tuple[int, float]]:
    return [(r["ts"], r["price"]) for r in
            store.rows("SELECT ts, price FROM fx_rates WHERE source='nerkh' AND symbol='USD' ORDER BY ts")]


class ContextFeeds:
    """Free market context, refreshed hourly, cached in the shared store, never blocking trading
    (any feed that fails is simply missing). All sources are public; no account or key needed.

    * fear_greed            - alternative.me Crypto Fear & Greed index (0 = extreme fear)
    * btc_funding_pct_8h    - Binance BTCUSDT perpetual funding rate (crowded longs when high)
    * wallex_vs_binance_pct - Wallex BTCUSDT mid vs Binance (local premium / stale quotes)
    * wallex_vs_nobitex_pct - Wallex BTCUSDT mid vs Nobitex, the largest Iranian exchange
    """
    KEY = "context_feeds"

    def __init__(self, store: Journal, exchange=None, transport: httpx.BaseTransport | None = None):
        self.store = store
        self.ex = exchange
        self.http = httpx.Client(timeout=12, transport=transport, headers={"User-Agent": "tradebot/0.1"})

    def _get(self, url, **params):
        r = self.http.get(url, params=params)
        r.raise_for_status()
        return r.json()

    def refresh(self) -> dict:
        items: dict = {}
        try:
            d = self._get("https://api.alternative.me/fng/", limit=1)["data"][0]
            items["fear_greed"] = {"value": int(d["value"]), "label": d["value_classification"]}
        except Exception as e:
            log.info("fear&greed unavailable: %s", e)
        try:
            d = self._get("https://fapi.binance.com/fapi/v1/premiumIndex", symbol="BTCUSDT")
            items["btc_funding_pct_8h"] = round(float(d["lastFundingRate"]) * 100, 4)
        except Exception as e:
            log.info("funding unavailable: %s", e)
        local = None
        try:
            st = (self.ex.market_stats() or {}).get("BTCUSDT") if self.ex else None
            if st and st.bid and st.ask:
                local = (st.bid + st.ask) / 2
        except Exception as e:
            log.info("wallex stats unavailable: %s", e)
        if local:
            try:
                d = self._get("https://api.binance.com/api/v3/ticker/bookTicker", symbol="BTCUSDT")
                ref = (float(d["bidPrice"]) + float(d["askPrice"])) / 2
                items["wallex_vs_binance_pct"] = round((local / ref - 1) * 100, 3)
            except Exception as e:
                log.info("binance ticker unavailable: %s", e)
            try:
                d = self._get("https://apiv2.nobitex.ir/v3/orderbook/BTCUSDT")
                b, a = float(d["bids"][0][0]), float(d["asks"][0][0])
                ref = (min(a, b) + max(a, b)) / 2
                items["wallex_vs_nobitex_pct"] = round((local / ref - 1) * 100, 3)
            except Exception as e:
                log.info("nobitex orderbook unavailable: %s", e)
        self.store.set(self.KEY, {"ts": int(time.time()), "items": items})
        return items

    def latest(self, max_age_s: float = 3 * 3600) -> dict:
        d = self.store.get(self.KEY) or {}
        return d.get("items", {}) if time.time() - d.get("ts", 0) <= max_age_s else {}
