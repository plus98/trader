"""Wallex REST client (https://developers.wallex.ir/docs).

Verified against the live public API (2026-12-01):
  * ``/v1/udf/history`` only really serves 3 resolutions: "1" (1m), "60" (1h)
    and "D" (1d). Other values either error or silently return 1m/1h bars, so
    5m/15m/30m are built from 1m and 4h/12h from 1h. Each call returns at most
    ~600 bars, so we page.
  * Some markets (e.g. USDTTMN) have ``is_market_type_enable: false``; the bot
    therefore always trades with marketable LIMIT orders.

Unverified (no testnet, needs an API key): exact order status enum and
whether balance ``value`` includes ``locked``. We treat ``free = value -
locked`` (under-estimates free funds if ``value`` is already free -> safe).
"""
from __future__ import annotations

import logging
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import httpx

from ..models import Balance, Candle, MarketInfo, MarketStats, Order, OrderBook, Side
from .base import TIMEFRAMES, Exchange, ExchangeError, aggregate, register

log = logging.getLogger(__name__)

# our timeframe -> (wallex resolution, base seconds)
_SOURCE = {
    "1m": ("1", 60), "5m": ("1", 60), "15m": ("1", 60), "30m": ("1", 60),
    "1h": ("60", 3600), "4h": ("60", 3600), "12h": ("60", 3600),
    "1d": ("D", 86400),
}
# Max bars Wallex returns per call, by resolution (verified: "D" stops at 399).
_PAGE_BARS = {"1": 500, "60": 500, "D": 390}


def fmt_decimal(value: float, places: int, rounding=ROUND_DOWN) -> str:
    q = Decimal(1).scaleb(-places) if places > 0 else Decimal(1)
    d = Decimal(str(value)).quantize(q, rounding=rounding)
    return format(d, "f")


@register("wallex")
def _factory(api_key=None, base_url="https://api.wallex.ir", timeout=15.0, **_):
    return WallexExchange(api_key=api_key, base_url=base_url, timeout=timeout)


class WallexExchange(Exchange):
    name = "wallex"

    def __init__(self, api_key: str | None = None, base_url: str = "https://api.wallex.ir",
                 timeout: float = 15.0, transport: httpx.BaseTransport | None = None):
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "tradebot/0.1"}
        if api_key:
            headers["x-api-key"] = api_key
        self._has_key = bool(api_key)
        self.http = httpx.Client(base_url=base_url, headers=headers, timeout=timeout,
                                 transport=transport)
        self._markets: dict[str, MarketInfo] | None = None
        self._markets_at = 0.0
        self._fees: dict[str, float] | None = None

    # ------------------------------------------------------------------ http
    def _request(self, method: str, path: str, *, params=None, json=None, retries: int = 2,
                 private: bool = False) -> dict:
        if private and not self._has_key:
            raise ExchangeError("WALLEX_API_KEY is not set (needed for account endpoints)")
        attempt = 0
        while True:
            try:
                r = self.http.request(method, path, params=params, json=json)
            except httpx.TransportError as e:
                if method == "GET" and attempt < retries:
                    attempt += 1
                    time.sleep(1.5 * attempt)
                    continue
                raise ExchangeError(f"network error on {method} {path}: {e}") from e
            if r.status_code >= 500 and method == "GET" and attempt < retries:
                attempt += 1
                time.sleep(1.5 * attempt)
                continue
            try:
                data = r.json()
            except ValueError:
                raise ExchangeError(f"non-JSON response {r.status_code} on {path}: {r.text[:200]}")
            if r.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
                msg = data.get("message") if isinstance(data, dict) else str(data)
                res = data.get("result") if isinstance(data, dict) else None
                if isinstance(res, dict) and res:   # the specific reason hides here, e.g. market closed
                    detail = "; ".join(f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}"
                                       for k, v in res.items())
                    msg = f"{msg} ({detail})" if msg else detail
                code = data.get("code", r.status_code) if isinstance(data, dict) else r.status_code
                raise ExchangeError(msg or "request failed", code=code, payload=data)
            return data

    # ----------------------------------------------------------- market data
    def markets(self) -> dict[str, MarketInfo]:
        if self._markets is None or time.time() - self._markets_at > 300:
            data = self._request("GET", "/hector/web/v1/markets")
            out = {}
            for m in data["result"]["markets"]:
                if not m.get("is_spot"):
                    continue
                out[m["symbol"]] = MarketInfo(
                    symbol=m["symbol"], base=m["base_asset"], quote=m["quote_asset"],
                    price_precision=int(m.get("price_precision") or 0),
                    amount_precision=int(m.get("amount_precision") or 0),
                    market_orders_allowed=bool(m.get("is_market_type_enable", False)),
                    last_price=float(m.get("price") or 0),
                    change_24h=float(m.get("change_24h") or 0),
                    quote_volume_24h=float(m.get("quote_volume_24h") or 0),
                )
            self._markets, self._markets_at = out, time.time()
        return self._markets

    def _history(self, symbol: str, resolution: str, start: int, end: int) -> list[Candle]:
        data = self._request("GET", "/v1/udf/history", params={
            "symbol": symbol, "resolution": resolution, "from": start, "to": end})
        if data.get("s") == "no_data":
            return []
        if data.get("s") != "ok":
            raise ExchangeError(f"udf/history: {data.get('errmsg') or data.get('s')}")
        return [Candle(int(t), float(o), float(h), float(l), float(c), float(v))
                for t, o, h, l, c, v in zip(data["t"], data["o"], data["h"], data["l"],
                                             data["c"], data["v"])]

    def candles(self, symbol: str, timeframe: str, start: int, end: int) -> list[Candle]:
        if timeframe not in _SOURCE:
            raise ExchangeError(f"unsupported timeframe {timeframe}; use one of {list(_SOURCE)}")
        res, base_sec = _SOURCE[timeframe]
        tf_sec = TIMEFRAMES[timeframe]
        start -= start % tf_sec  # align so the first aggregated bucket is complete
        page = _PAGE_BARS.get(res, 390) * base_sec
        bars: dict[int, Candle] = {}
        cur = start
        while cur <= end:
            chunk_end = min(cur + page - 1, end)
            for c in self._history(symbol, res, cur, chunk_end):
                if start <= c.ts <= end:
                    bars[c.ts] = c
            cur = chunk_end + 1
        out = [bars[k] for k in sorted(bars)]
        return aggregate(out, tf_sec) if tf_sec != base_sec else out

    def market_stats(self) -> dict[str, MarketStats] | None:
        """GET /v1/markets: bid/ask/24h stats for all ~370 markets in one request."""
        r = self._request("GET", "/v1/markets")["result"]["symbols"]
        out = {}
        for sym, v in r.items():
            st = v.get("stats") or {}

            def f(key, src=st):
                try:
                    return float(src.get(key) or 0)
                except (TypeError, ValueError):
                    return 0.0
            out[sym] = MarketStats(sym, f("bidPrice"), f("askPrice"), f("lastPrice"), f("bidVolume"),
                                   f("askVolume"), f("24h_quoteVolume"), f("24h_ch"), f("minNotional", v),
                                   f("24h_highPrice"))
        return out

    def orderbook(self, symbol: str) -> OrderBook:
        r = self._request("GET", "/v1/depth", params={"symbol": symbol})["result"]
        asks = sorted(((float(x["price"]), float(x["quantity"])) for x in r.get("ask", [])))
        bids = sorted(((float(x["price"]), float(x["quantity"])) for x in r.get("bid", [])),
                      reverse=True)
        return OrderBook(bids=bids, asks=asks)

    # --------------------------------------------------------------- account
    def balances(self) -> dict[str, Balance]:
        r = self._request("GET", "/v1/account/balances", private=True)["result"]["balances"]
        out = {}
        for asset, b in r.items():
            value, locked = float(b.get("value") or 0), float(b.get("locked") or 0)
            out[asset] = Balance(asset=asset, free=max(value - locked, 0.0), locked=locked)
        return out

    def taker_fee_rate(self, symbol: str) -> float | None:
        try:
            if self._fees is None:
                r = self._request("GET", "/v1/account/fee", private=True)["result"]
                # result also holds non-market keys such as "default": [] - skip those
                self._fees = {k: float(v.get("takerFeeRate") or 0) for k, v in r.items()
                              if isinstance(v, dict) and v.get("takerFeeRate") is not None}
            return self._fees.get(symbol)
        except ExchangeError as e:
            log.warning("could not fetch fee rates: %s", e)
            return None

    def place_limit_order(self, symbol: str, side: Side, quantity: float, price: float,
                          client_id: str) -> Order:
        m = self.market(symbol)
        body = {
            "symbol": symbol,
            "side": side.value,
            "type": "LIMIT",
            "quantity": fmt_decimal(quantity, m.amount_precision, ROUND_DOWN),
            "price": fmt_decimal(price, m.price_precision,
                                 ROUND_UP if side == Side.BUY else ROUND_DOWN),
            "client_id": client_id,
        }
        try:
            data = self._request("POST", "/v1/account/orders", json=body, retries=0, private=True)
        except ExchangeError as e:
            # Never blindly retry an order: if it was a network error, ask the
            # exchange whether it landed.
            if e.code is None:
                try:
                    return self.get_order(client_id)
                except ExchangeError:
                    pass
            raise
        return self._parse_order(data["result"], fallback=body)

    def get_order(self, client_id: str) -> Order:
        data = self._request("GET", f"/v1/account/orders/{client_id}", private=True)
        return self._parse_order(data["result"])

    def cancel_order(self, client_id: str) -> Order | None:
        try:
            data = self._request("DELETE", "/v1/account/orders",
                                 json={"clientOrderId": client_id}, retries=0, private=True)
        except ExchangeError as e:
            log.warning("cancel %s failed: %s", client_id, e)
            return None
        res = data.get("result")
        return self._parse_order(res) if isinstance(res, dict) and res else None

    @staticmethod
    def _parse_order(r: dict, fallback: dict | None = None) -> Order:
        fb = fallback or {}

        def f(key, default=0.0):
            v = r.get(key)
            return float(v) if v not in (None, "") else default

        executed_qty = f("executedQty")
        executed_sum = f("executedSum")
        if not executed_sum and r.get("fills"):
            executed_sum = sum(float(x["price"]) * float(x["quantity"]) for x in r["fills"])
        status = str(r.get("status") or "")
        active = r.get("active")
        if active is None:
            active = status.upper() in ("NEW", "PARTIALLY_FILLED", "")
        return Order(
            client_id=r.get("clientOrderId") or fb.get("client_id", ""),
            symbol=r.get("symbol") or fb.get("symbol", ""),
            side=Side(str(r.get("side") or fb.get("side", "BUY")).upper()),
            type=str(r.get("type") or fb.get("type", "LIMIT")),
            price=f("price", None) if r.get("price") is not None else None,
            quantity=f("origQty", float(fb.get("quantity", 0) or 0)),
            executed_qty=executed_qty,
            executed_quote=executed_sum,
            fee=f("fee"),
            active=bool(active),
            status=status,
            raw=r,
        )
