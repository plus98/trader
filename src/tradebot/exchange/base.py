"""Exchange interface. Add Tabdeal (or any other venue) by implementing this."""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Balance, Candle, MarketInfo, MarketStats, Order, OrderBook, Side

# Timeframe -> seconds
TIMEFRAMES = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "4h": 14400, "12h": 43200, "1d": 86400,
}


class ExchangeError(Exception):
    def __init__(self, message: str, code: int | None = None, payload: dict | None = None):
        super().__init__(f"[{code}] {message}" if code is not None else message)
        self.code = code
        self.payload = payload or {}


class Exchange(ABC):
    name: str = "base"

    # ---- public market data ----
    @abstractmethod
    def markets(self) -> dict[str, MarketInfo]: ...

    def market(self, symbol: str) -> MarketInfo:
        m = self.markets().get(symbol)
        if m is None:
            raise ExchangeError(f"unknown symbol {symbol}")
        return m

    @abstractmethod
    def candles(self, symbol: str, timeframe: str, start: int, end: int) -> list[Candle]:
        """Candles with open-time in [start, end], oldest first."""

    @abstractmethod
    def orderbook(self, symbol: str) -> OrderBook: ...

    # ---- private / account ----
    @abstractmethod
    def balances(self) -> dict[str, Balance]: ...

    @abstractmethod
    def place_limit_order(self, symbol: str, side: Side, quantity: float, price: float,
                          client_id: str) -> Order: ...

    @abstractmethod
    def get_order(self, client_id: str) -> Order: ...

    @abstractmethod
    def cancel_order(self, client_id: str) -> Order | None: ...

    def taker_fee_rate(self, symbol: str) -> float | None:
        """Account-specific taker fee if the venue exposes it."""
        return None

    def market_stats(self) -> dict[str, MarketStats] | None:
        """Top-of-book + 24h stats for every market in one call, if the venue offers it.
        None = not supported (the engine then fetches order books one by one)."""
        return None

    def is_market_open(self, symbol: str, now: float) -> bool:
        """Crypto trades 24/7. Session-based venues (TSE: Sat-Wed 09:00-12:30
        Tehran, forex: Mon-Fri, ...) override this."""
        return True


# ---------------------------------------------------------------- registry
# Adapters register themselves here; config `exchange.name` picks one.
# To add a venue (Tabdeal, a forex broker, a TSE broker, a gold/silver
# platform): subclass Exchange, then add a factory entry below.
_REGISTRY: dict[str, "callable"] = {}


def register(name: str):
    def deco(factory):
        _REGISTRY[name] = factory
        return factory
    return deco


def create_exchange(name: str, **kwargs) -> Exchange:
    if name not in _REGISTRY:
        raise ExchangeError(f"unknown exchange '{name}'. Available: {sorted(_REGISTRY)}")
    return _REGISTRY[name](**kwargs)


def aggregate(candles: list[Candle], seconds: int) -> list[Candle]:
    """Merge small candles into buckets aligned to multiples of ``seconds`` (UTC)."""
    out: list[Candle] = []
    bucket: list[Candle] = []
    key = None
    for c in candles:
        k = c.ts - c.ts % seconds
        if key is not None and k != key:
            out.append(_merge(key, bucket))
            bucket = []
        key = k
        bucket.append(c)
    if bucket:
        out.append(_merge(key, bucket))  # type: ignore[arg-type]
    return out


def _merge(ts: int, b: list[Candle]) -> Candle:
    return Candle(ts=ts, open=b[0].open, high=max(x.high for x in b), low=min(x.low for x in b),
                  close=b[-1].close, volume=sum(x.volume for x in b))


def closed_only(candles: list[Candle], timeframe: str, now: float) -> list[Candle]:
    """Drop the still-forming last candle."""
    sec = TIMEFRAMES[timeframe]
    return [c for c in candles if c.ts + sec <= now]
