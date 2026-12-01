"""Paper exchange: real market data from a live exchange, simulated fills and balances.

Marketable limit orders fill immediately by walking the real order book; the
limit price caps slippage. Unfillable remainders are cancelled (IOC-like),
matching how the live engine uses orders.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..models import Balance, Candle, MarketInfo, Order, OrderBook, Side
from .base import Exchange, ExchangeError


class PaperExchange(Exchange):
    name = "paper"

    def __init__(self, data: Exchange, quote_asset: str, starting_quote: float,
                 fee_rate: float, state_file: Path | None = None,
                 starting_balances: dict | None = None):
        self.data = data
        self.fee_rate = fee_rate
        self.state_file = state_file
        self._orders: dict[str, Order] = {}
        self._bal: dict[str, float] = ({k: float(v) for k, v in starting_balances.items()}
                                       if starting_balances else {quote_asset: starting_quote})
        if state_file and state_file.exists():
            self._bal = json.loads(state_file.read_text())["balances"]

    # market data is delegated
    def markets(self) -> dict[str, MarketInfo]:
        return self.data.markets()

    def candles(self, symbol: str, timeframe: str, start: int, end: int) -> list[Candle]:
        return self.data.candles(symbol, timeframe, start, end)

    def orderbook(self, symbol: str) -> OrderBook:
        return self.data.orderbook(symbol)

    def taker_fee_rate(self, symbol: str) -> float | None:
        return self.fee_rate

    def is_market_open(self, symbol: str, now: float) -> bool:
        return self.data.is_market_open(symbol, now)

    def market_stats(self):
        return self.data.market_stats()

    def balances(self) -> dict[str, Balance]:
        return {a: Balance(a, v) for a, v in self._bal.items()}

    def _save(self) -> None:
        if self.state_file:
            self.state_file.write_text(json.dumps({"balances": self._bal}, indent=2))

    def place_limit_order(self, symbol: str, side: Side, quantity: float, price: float,
                          client_id: str) -> Order:
        m = self.market(symbol)
        book = self.orderbook(symbol)
        levels = book.asks if side == Side.BUY else book.bids
        remaining, filled, quote = quantity, 0.0, 0.0
        for lvl_price, lvl_qty in levels:
            if (side == Side.BUY and lvl_price > price) or (side == Side.SELL and lvl_price < price):
                break
            take = min(remaining, lvl_qty)
            filled += take
            quote += take * lvl_price
            remaining -= take
            if remaining <= 1e-12:
                break
        fee = quote * self.fee_rate
        if side == Side.BUY:
            cost = quote + fee
            if cost > self._bal.get(m.quote, 0) + 1e-9:
                raise ExchangeError("paper: insufficient quote balance", code=422)
            self._bal[m.quote] = self._bal.get(m.quote, 0) - cost
            self._bal[m.base] = self._bal.get(m.base, 0) + filled
        else:
            if filled > self._bal.get(m.base, 0) + 1e-12:
                raise ExchangeError("paper: insufficient base balance", code=422)
            self._bal[m.base] = self._bal.get(m.base, 0) - filled
            self._bal[m.quote] = self._bal.get(m.quote, 0) + quote - fee
        order = Order(client_id=client_id, symbol=symbol, side=side, type="LIMIT", price=price,
                      quantity=quantity, executed_qty=filled, executed_quote=quote, fee=fee,
                      active=False, status="FILLED" if remaining <= 1e-12 else
                      ("PARTIALLY_FILLED_CANCELED" if filled else "CANCELED"))
        self._orders[client_id] = order
        self._save()
        return order

    def get_order(self, client_id: str) -> Order:
        if client_id not in self._orders:
            raise ExchangeError("order not found", code=404)
        return self._orders[client_id]

    def cancel_order(self, client_id: str) -> Order | None:
        return self._orders.get(client_id)
