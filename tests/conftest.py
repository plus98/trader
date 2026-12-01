"""Shared fakes: an in-memory venue (registered like any real adapter) and a scripted Claude."""
from __future__ import annotations

import math

import pytest

from tradebot.exchange.base import Exchange, ExchangeError, register
from tradebot.models import Balance, Candle, MarketInfo, Order, OrderBook, Side


def trend_candles(n: int, start: float = 100.0, drift: float = 0.002, amp: float = 0.01,
                  t0: int = 1_700_000_000, step: int = 3600) -> list[Candle]:
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + drift + amp * math.sin(i / 5))
        out.append(Candle(t0 + i * step, o, max(o, p) * 1.002, min(o, p) * 0.998, p, 10.0))
    return out


class FakeVenue(Exchange):
    name = "fake"

    def __init__(self, candles=None, spread=0.001, depth=1e9, **_):
        self.depth = depth
        self.c = candles or trend_candles(600)
        self.spread = spread
        self.now_price = self.c[-1].close
        self.placed: list[dict] = []

    def markets(self):
        return {"BTCTMN": MarketInfo("BTCTMN", "BTC", "TMN", 0, 8, True, self.now_price),
                "BTCUSDT": MarketInfo("BTCUSDT", "BTC", "USDT", 2, 8, True, 60000.0)}

    def candles(self, symbol, timeframe, start, end):
        return [c for c in self.c if start <= c.ts <= end]

    def orderbook(self, symbol):
        p = self.now_price
        return OrderBook(bids=[(p * (1 - self.spread / 2), self.depth)], asks=[(p * (1 + self.spread / 2), self.depth)])

    def balances(self):
        return {}

    def place_limit_order(self, symbol, side, quantity, price, client_id):
        self.placed.append({"symbol": symbol, "side": side, "qty": quantity, "price": price})
        raise ExchangeError("fake venue does not trade; use PaperExchange")

    def get_order(self, client_id):
        raise ExchangeError("not found", 404)

    def cancel_order(self, client_id):
        return None


_VENUE: dict = {}


@register("fake")
def _fake_factory(**kw):
    return _VENUE["v"]


@pytest.fixture
def venue():
    v = FakeVenue()
    _VENUE["v"] = v
    return v


class FakeLLM:
    """Stands in for tradebot.llm.MeteredLLM; returns scripted JSON."""
    name = "fake"

    def __init__(self, decision="approve", confidence=0.9):
        self.decision, self.confidence = decision, confidence
        self.calls: list[tuple[str, str]] = []

    def json_call(self, system, user, schema, max_tokens=16000, purpose="other"):
        self.calls.append((system, user))
        props = schema["properties"]
        if "decision" in props:
            return {"decision": self.decision, "confidence": self.confidence, "reasoning": "scripted",
                    "key_risks": [], "lessons_applied": []}
        if "lesson" in props:
            return {"problem_type": "none", "scope": "unclear", "lesson": "keep following the plan",
                    "tags": ["process"], "was_good_process": True}
        n = user.count("<channel_post index=")
        item_props = props.get("items", {}).get("items", {}).get("properties", {})
        if "claims" in item_props:   # macro news extraction
            return {"items": [{"index": i, "relevant": True, "event_type": "fx_policy",
                               "summary": f"border reopening {i}",
                               "claims": [{"asset": "USDT_TMN", "direction": "down", "horizon_hours": 24,
                                           "confidence": 0.8, "basis": "implied"}]} for i in range(n)]}
        return {"items": [{"index": i, "is_signal": True, "asset": "BTC", "quote": "TMN",
                           "direction": "long", "entry": 0, "targets": [], "stop": 0, "timeframe": "",
                           "confidence": 0.7, "summary": "buy BTC"} for i in range(n)]}
