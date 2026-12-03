"""Nobitex adapter (https://apidocs.nobitex.ir), the largest Iranian exchange.

Conventions it hides from the engine, so strategies/risk/core work unchanged:
  * Nobitex quotes Iranian markets in RIAL (`BTCIRT`, currency `rls`); the engine works in
    TOMAN like Wallex. ``BTCIRT`` is exposed as ``BTCTMN``, prices / balances are divided by 10
    (and multiplied back when placing orders). Exception (verified live): UDF candles of IRT
    markets are already in Toman.
  * API-key auth: Ed25519 signature over ``timestamp + METHOD + path?query + raw_body``
    (headers Nobitex-Key / Nobitex-Signature / Nobitex-Timestamp; +-30 s clock skew).
  * Orders can be looked up by ``clientOrderId`` only while open, so the adapter remembers the
    exchange id of every order it places.

Keys: NOBITEX_API_KEY / NOBITEX_PRIVATE_KEY (or NOBITEX_API / NOBITEX_SECRET) in .env.
Use READ + TRADE permissions only; never WITHDRAW.
Verified live 2026-12-01: signed READ calls work from this server; public data shapes as below.
Not verified without funds: order placement responses (taken from the official OpenAPI spec).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from decimal import ROUND_DOWN, ROUND_UP
from urllib.parse import urlencode

import httpx

from ..models import Balance, Candle, MarketInfo, MarketStats, Order, OrderBook, Side
from .base import TIMEFRAMES, Exchange, ExchangeError, aggregate, register
from .wallex import fmt_decimal

log = logging.getLogger(__name__)

BASE_URL = "https://apiv2.nobitex.ir"
USER_AGENT = "TraderBot/tradebot-0.1"
_RES = {"1m": ("1", 60), "5m": ("5", 300), "15m": ("15", 900), "30m": ("30", 1800),
        "1h": ("60", 3600), "4h": ("240", 14400), "12h": ("720", 43200), "1d": ("D", 86400)}
# Minimum order values (not in the API docs; conservative): Toman markets / USDT markets
MIN_NOTIONAL = {"TMN": 300_000.0, "USDT": 5.0}


def _decimals(s: str) -> int:
    s = str(s)
    return len(s.split(".")[1].rstrip("0")) if "." in s else 0


def to_nobitex(symbol: str) -> str:
    return symbol[:-3] + "IRT" if symbol.endswith("TMN") else symbol


def from_nobitex(symbol: str) -> str:
    return symbol[:-3] + "TMN" if symbol.endswith("IRT") else symbol


def split_symbol(symbol: str) -> tuple[str, str]:
    """Our symbol -> (src, dst) Nobitex currency codes, e.g. BTCTMN -> (btc, rls)."""
    if symbol.endswith("TMN"):
        return symbol[:-3].lower(), "rls"
    if symbol.endswith("USDT"):
        return symbol[:-4].lower(), "usdt"
    raise ExchangeError(f"unsupported Nobitex symbol {symbol}")


@register("nobitex")
def _factory(api_key=None, timeout=15.0, **_):
    return NobitexExchange(timeout=timeout)


class NobitexExchange(Exchange):
    name = "nobitex"

    def __init__(self, api_key: str | None = None, private_key: str | None = None, timeout: float = 15.0,
                 transport: httpx.BaseTransport | None = None, base_url: str = BASE_URL):
        self.api_key = (api_key or os.environ.get("NOBITEX_API_KEY") or os.environ.get("NOBITEX_API") or "").strip()
        priv = (private_key or os.environ.get("NOBITEX_PRIVATE_KEY") or os.environ.get("NOBITEX_SECRET") or "").strip()
        self._signer = None
        if priv:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            raw = base64.urlsafe_b64decode(priv + "=" * (-len(priv) % 4))
            self._signer = Ed25519PrivateKey.from_private_bytes(raw[:32])
        self.http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport,
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._markets: dict[str, MarketInfo] | None = None
        self._markets_at = 0.0
        self._ids: dict[str, int] = {}       # clientOrderId -> exchange order id

    # ------------------------------------------------------------------ http
    def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                 private: bool = False, retries: int = 2) -> dict:
        full = path + ("?" + urlencode(params) if params else "")
        raw = json.dumps(body, separators=(",", ":")) if body is not None else ""
        attempt = 0
        while True:
            headers = {"Content-Type": "application/json"} if raw else {}
            if private:
                if not (self.api_key and self._signer):
                    raise ExchangeError("Nobitex API key not configured (NOBITEX_API_KEY / NOBITEX_PRIVATE_KEY)")
                ts = str(int(time.time()))
                sig = self._signer.sign((ts + method.upper() + full + raw).encode())
                headers.update({"Nobitex-Key": self.api_key, "Nobitex-Timestamp": ts,
                                "Nobitex-Signature": base64.urlsafe_b64encode(sig).decode()})
            try:
                r = self.http.request(method, full, content=raw or None, headers=headers)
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
            if r.status_code >= 400 or (isinstance(data, dict) and data.get("status") == "failed"):
                msg = (data.get("message") or data.get("detail") or data.get("code") or "request failed") \
                    if isinstance(data, dict) else str(data)
                code = data.get("code", r.status_code) if isinstance(data, dict) else r.status_code
                raise ExchangeError(str(msg), code=code if isinstance(code, int) else r.status_code, payload=data)
            return data

    # ------------------------------------------------------------ market data
    def _stats_raw(self) -> dict:
        return self._request("GET", "/market/stats").get("stats", {})

    def _books_raw(self) -> dict:
        d = self._request("GET", "/v3/orderbook/all")
        return {k: v for k, v in d.items() if isinstance(v, dict)}

    def markets(self) -> dict[str, MarketInfo]:
        if self._markets is None or time.time() - self._markets_at > 300:
            stats, books = self._stats_raw(), self._books_raw()
            out = {}
            for key, s in stats.items():
                if s.get("isClosed") or "-" not in key:
                    continue
                src, dst = key.split("-", 1)
                quote = "TMN" if dst == "rls" else dst.upper()
                if quote not in ("TMN", "USDT"):
                    continue
                sym = src.upper() + quote
                f = 10.0 if quote == "TMN" else 1.0
                book = books.get(to_nobitex(sym), {})
                levels = (book.get("bids") or [])[:5] + (book.get("asks") or [])[:5]
                pp = max([_decimals(p) for p, _ in levels] or [2])
                ap = max([_decimals(q) for _, q in levels] or [6])
                if quote == "TMN":
                    pp = max(pp - 1, 0) + 1          # Rial integers become Toman with one decimal
                out[sym] = MarketInfo(
                    symbol=sym, base=src.upper(), quote=quote, price_precision=min(pp, 8),
                    amount_precision=min(ap, 8), market_orders_allowed=True,
                    last_price=float(s.get("latest") or 0) / f, change_24h=float(s.get("dayChange") or 0),
                    quote_volume_24h=float(s.get("volumeDst") or 0) / f, min_notional=MIN_NOTIONAL[quote])
            self._markets, self._markets_at = out, time.time()
        return self._markets

    def market_stats(self) -> dict[str, MarketStats]:
        books = self._books_raw()
        mk = self.markets()
        out = {}
        for nsym, b in books.items():
            sym = from_nobitex(nsym)
            if sym not in mk:
                continue
            f = 10.0 if sym.endswith("TMN") else 1.0
            bid = b.get("bids") or []
            ask = b.get("asks") or []
            out[sym] = MarketStats(
                sym, float(bid[0][0]) / f if bid else 0.0, float(ask[0][0]) / f if ask else 0.0,
                float(b.get("lastTradePrice") or 0) / f, float(bid[0][1]) if bid else 0.0,
                float(ask[0][1]) if ask else 0.0, mk[sym].quote_volume_24h, mk[sym].change_24h,
                mk[sym].min_notional)
        return out

    def candles(self, symbol: str, timeframe: str, start: int, end: int) -> list[Candle]:
        if timeframe not in _RES:
            raise ExchangeError(f"unsupported timeframe {timeframe}")
        res, sec = _RES[timeframe]
        f = 1.0    # unlike the rest of the API, UDF candles of IRT markets are already in Toman
        bars: dict[int, Candle] = {}
        cur = start - start % sec
        while cur <= end:
            to = min(cur + 480 * sec, end)
            d = self._request("GET", "/market/udf/history",
                              params={"symbol": to_nobitex(symbol), "resolution": res, "from": cur, "to": to})
            if d.get("s") == "ok":
                for t, o, h, lo, c, v in zip(d["t"], d["o"], d["h"], d["l"], d["c"], d["v"]):
                    if start <= t <= end:
                        bars[int(t)] = Candle(int(t), float(o) / f, float(h) / f, float(lo) / f, float(c) / f, float(v))
            elif d.get("s") not in ("no_data", None):
                raise ExchangeError(f"udf/history: {d.get('errmsg') or d.get('s')}")
            cur = to + 1
        out = [bars[k] for k in sorted(bars)]
        tf_sec = TIMEFRAMES[timeframe]
        return aggregate(out, tf_sec) if tf_sec != sec else out

    def orderbook(self, symbol: str) -> OrderBook:
        try:
            d = self._request("GET", f"/v3/orderbook/{to_nobitex(symbol)}")
        except ExchangeError as e:
            # Verified 2026-12-01: the single-market book for USDTIRT answers 403 (HTML) while the
            # all-markets book still contains it. Fall back to that.
            d = self._books_raw().get(to_nobitex(symbol))
            if not d:
                raise e
        f = 10.0 if symbol.endswith("TMN") else 1.0
        bids = sorted(((float(p) / f, float(q)) for p, q in d.get("bids", [])), reverse=True)
        asks = sorted((float(p) / f, float(q)) for p, q in d.get("asks", []))
        return OrderBook(bids=bids, asks=asks)

    # Level-1 taker fees (no account fee endpoint is used): Toman markets 0.25% (seen on a real
    # USDT/TMN fill 2026-12-03), USDT markets 0.13%.
    TAKER_FEES = {"TMN": 0.0025, "USDT": 0.0013}

    def taker_fee_rate(self, symbol: str) -> float | None:
        return next((f for q, f in self.TAKER_FEES.items() if symbol.endswith(q)), None)

    # --------------------------------------------------------------- account
    def balances(self) -> dict[str, Balance]:
        d = self._request("POST", "/users/wallets/list", body={"type": "spot", "includeDepositAddresses": False},
                          private=True)
        out = {}
        for w in d.get("wallets", []):
            cur = str(w.get("currency", "")).lower()
            f = 10.0 if cur == "rls" else 1.0
            asset = "TMN" if cur == "rls" else cur.upper()
            total = float(w.get("balance") or 0) / f
            blocked = float(w.get("blockedBalance") or 0) / f
            out[asset] = Balance(asset, free=max(total - blocked, 0.0), locked=blocked)
        return out

    def place_limit_order(self, symbol: str, side: Side, quantity: float, price: float,
                          client_id: str) -> Order:
        m = self.market(symbol)
        src, dst = split_symbol(symbol)
        f = 10 if dst == "rls" else 1
        px = price * f
        body = {"type": "buy" if side == Side.BUY else "sell", "execution": "limit",
                "srcCurrency": src, "dstCurrency": dst,
                "amount": fmt_decimal(quantity, m.amount_precision, ROUND_DOWN),
                "price": fmt_decimal(px, 0 if dst == "rls" else m.price_precision,
                                     ROUND_UP if side == Side.BUY else ROUND_DOWN),
                "clientOrderId": client_id}
        try:
            d = self._request("POST", "/market/orders/add", body=body, private=True, retries=0)
        except ExchangeError as e:
            if e.code is None:      # network error: did it land?
                try:
                    return self.get_order(client_id)
                except ExchangeError:
                    pass
            raise
        o = self._parse_order(d["order"], symbol)
        if d["order"].get("id"):
            self._ids[client_id] = int(d["order"]["id"])
        return o

    def get_order(self, client_id: str) -> Order:
        body = {"id": self._ids[client_id]} if client_id in self._ids else {"clientOrderId": client_id}
        d = self._request("POST", "/market/orders/status", body=body, private=True)
        return self._parse_order(d["order"])

    def cancel_order(self, client_id: str) -> Order | None:
        body = ({"order": self._ids[client_id]} if client_id in self._ids else {"clientOrderId": client_id})
        body["status"] = "canceled"
        try:
            d = self._request("POST", "/market/orders/update-status", body=body, private=True, retries=0)
        except ExchangeError as e:
            log.warning("cancel %s failed: %s", client_id, e)
            return None
        return self._parse_order(d["order"]) if isinstance(d.get("order"), dict) else None

    def _parse_order(self, o: dict, symbol: str | None = None) -> Order:
        market = str(o.get("market") or "")            # e.g. "BTC-USDT", "BTC-RLS"
        if not symbol and "-" in market:
            b, q = market.split("-", 1)
            symbol = b + ("TMN" if q.upper() in ("RLS", "IRT") else q.upper())
        tmn = (symbol or "").endswith("TMN")
        f = 10.0 if tmn else 1.0

        def num(k):
            try:
                return float(o.get(k) or 0)
            except (TypeError, ValueError):
                return 0.0
        status = str(o.get("status") or "")
        return Order(client_id=o.get("clientOrderId") or "", symbol=symbol or "",
                     side=Side.BUY if str(o.get("type")).lower() == "buy" else Side.SELL,
                     type=str(o.get("execution") or "Limit").upper(), price=num("price") / f,
                     quantity=num("amount"), executed_qty=num("matchedAmount"),
                     executed_quote=num("totalPrice") / f, fee=num("fee"),
                     active=status in ("New", "Active", "Inactive"), status=status.upper(), raw=o)
