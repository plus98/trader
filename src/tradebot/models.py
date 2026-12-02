"""Plain data types shared across the bot."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class Action(str, Enum):
    BUY = "BUY"      # open / add long
    SELL = "SELL"    # close long
    HOLD = "HOLD"


@dataclass(frozen=True)
class Candle:
    ts: int          # open time, unix seconds (UTC)
    open: float
    high: float
    low: float
    close: float
    volume: float


class AssetClass(str, Enum):
    CRYPTO = "crypto"
    FOREX = "forex"
    STOCK = "stock"            # e.g. Tehran Stock Exchange
    COMMODITY = "commodity"    # gold, silver, copper, ...
    FUND = "fund"


@dataclass(frozen=True)
class MarketInfo:
    """Venue-neutral instrument description. Every adapter fills this in, so
    the engine/risk/strategy code never needs to know which market it trades."""
    symbol: str
    base: str
    quote: str
    price_precision: int
    amount_precision: int
    market_orders_allowed: bool
    last_price: float
    change_24h: float = 0.0
    quote_volume_24h: float = 0.0
    asset_class: AssetClass = AssetClass.CRYPTO
    min_notional: float = 0.0          # smallest order value in quote currency (0 = unknown)
    lot_size: float = 0.0              # e.g. share lots / contract size (0 = any)
    price_band_pct: float | None = None  # daily limit up/down, e.g. TSE (None = no band)


@dataclass(frozen=True)
class MarketStats:
    """One market's live top-of-book and 24h stats, from a single bulk call for ALL markets."""
    symbol: str
    bid: float
    ask: float
    last: float
    bid_qty: float
    ask_qty: float
    quote_volume_24h: float
    change_24h: float
    min_notional: float = 0.0
    high_24h: float = 0.0              # 0 = unknown

    @property
    def spread_pct(self) -> float | None:
        if self.bid <= 0 or self.ask <= 0:
            return None
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) * 100

    def book(self) -> "OrderBook":
        """A one-level book - fine for prices and display, NOT for sizing an order."""
        return OrderBook(bids=[(self.bid, self.bid_qty)] if self.bid > 0 else [],
                         asks=[(self.ask, self.ask_qty)] if self.ask > 0 else [])


@dataclass
class Balance:
    asset: str
    free: float
    locked: float = 0.0

    @property
    def total(self) -> float:
        return self.free + self.locked


@dataclass
class OrderBook:
    bids: list[tuple[float, float]]   # best (highest) first
    asks: list[tuple[float, float]]   # best (lowest) first

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread_pct(self) -> float | None:
        if self.mid is None or not self.mid:
            return None
        return (self.best_ask - self.best_bid) / self.mid * 100


@dataclass
class Order:
    client_id: str
    symbol: str
    side: Side
    type: str
    price: float | None
    quantity: float
    executed_qty: float = 0.0
    executed_quote: float = 0.0     # sum(price*qty) of fills
    fee: float = 0.0
    active: bool = True
    status: str = "NEW"
    raw: dict = field(default_factory=dict)

    @property
    def avg_price(self) -> float | None:
        if self.executed_qty <= 0:
            return None
        return self.executed_quote / self.executed_qty


@dataclass
class Signal:
    action: Action
    strategy: str
    reason: str
    strength: float = 0.5           # 0..1, how convinced the rule is


@dataclass
class Position:
    symbol: str
    qty: float
    entry_price: float
    stop: float
    take_profit: float | None
    highest: float
    opened_at: int
    strategy: str
    entry_fee: float = 0.0
    risk_per_unit: float = 0.0      # entry - initial stop, for R-multiples
    context_id: int | None = None   # decision-context row, used for learning
