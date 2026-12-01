"""Core trend allocation: hold an asset only while its daily trend is up.

Pure functions (no I/O), shared by the live engine and the research harness so what is tested is
exactly what trades.

Rule (per asset, evaluated on CLOSED daily candles):
  * "on"  when close > SMA(n) x (1 + band)
  * "off" when close < SMA(n) x (1 - band)
  * inside the band: keep the previous state (hysteresis, avoids whipsaw)
Target weight = configured weight while "on", 0 while "off"; the rest of the account stays in
the quote currency (USDT). Rebalance only when a weight is off target by more than ``drift``
(absolute, e.g. 0.10 = 10 percentage points) or an asset must be fully exited.

Evidence (BTC 50% + gold 50%, Binance 2020-05..2026-11, 0.20%/side): 24-37%/yr, max drawdown
19-46%, Sharpe 1.03-1.48 across SMA 50-200 x band 0-5%; ~5 trades per asset per year.
"""
from __future__ import annotations

from dataclasses import dataclass


def sma(values: list[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def trend_state(closes: list[float], n: int, band: float, prev: bool | None) -> bool | None:
    """True = hold, False = out, None = not enough history yet."""
    s = sma(closes, n)
    if s is None:
        return None
    c = closes[-1]
    if c > s * (1 + band):
        return True
    if c < s * (1 - band):
        return False
    return bool(prev)          # inside the band: keep the previous state (unknown -> out)


def replay_state(closes: list[float], n: int, band: float) -> bool | None:
    """State after walking the whole history (seeds the live state on first start)."""
    state = None
    total = 0.0
    for i, c in enumerate(closes):
        total += c
        if i >= n:
            total -= closes[i - n]
        if i >= n - 1:
            s = total / n
            if c > s * (1 + band):
                state = True
            elif c < s * (1 - band):
                state = False
            else:
                state = bool(state)
    return state


def target_weights(states: dict[str, bool | None], weights: dict[str, float]) -> dict[str, float]:
    return {sym: w for sym, w in weights.items() if states.get(sym)}


@dataclass
class CoreOrder:
    symbol: str
    side: str            # "BUY" | "SELL"
    value: float         # in quote currency
    reason: str


def rebalance_orders(current: dict[str, float], target_w: dict[str, float], equity: float,
                     drift: float, min_order: dict[str, float] | float,
                     universe: list[str] | None = None) -> list[CoreOrder]:
    """``current``: value held per core symbol (quote currency). Sells come before buys so the
    buys can use the proceeds."""
    if equity <= 0:
        return []
    syms = list(dict.fromkeys([*(universe or []), *current, *target_w]))
    sells, buys = [], []
    for s in syms:
        mo = min_order.get(s, 0.0) if isinstance(min_order, dict) else min_order
        cur = max(current.get(s, 0.0), 0.0)
        tgt_w = target_w.get(s, 0.0)
        tgt = tgt_w * equity
        cur_w = cur / equity
        if tgt_w == 0:
            if cur >= mo and cur > 0:
                sells.append(CoreOrder(s, "SELL", cur, "trend off"))
            continue
        if abs(cur_w - tgt_w) <= drift:
            continue
        delta = tgt - cur
        if abs(delta) < mo:
            continue
        if delta > 0:
            buys.append(CoreOrder(s, "BUY", delta, "trend on" if cur < mo else "rebalance up"))
        else:
            sells.append(CoreOrder(s, "SELL", -delta, "rebalance down"))
    return sells + buys
