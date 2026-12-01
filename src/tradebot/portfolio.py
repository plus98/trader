"""Portfolio management: adopt existing holdings, fund entries, rotate between coins.

Pure functions (no I/O) so they are easy to test; the engine calls them.

* adopt:    coins already in the account (worth >= min order) become managed positions with a
            wider stop (they were held as investments, not entered on a signal).
* funding:  when an approved entry needs more quote currency (Toman) than is free, sell
            ``funding_assets`` (e.g. USDT) first, then - if rotation is on - part of the
            weakest open position, but only if it is clearly weaker than the coin being bought.
* slippage: walk the real order book before trading; skip if the average fill would be worse
            than ``max_slippage_pct``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import OrderBook, Side


def trend_score(snap: dict) -> float:
    """Simple, comparable trend strength: distance above EMA50 plus half the distance above
    EMA200 (both in fractions). Positive = uptrend, negative = downtrend."""
    c = snap.get("close")
    e50, e200 = snap.get("ema50"), snap.get("ema200")
    if not c or not e50:
        return 0.0
    s = c / e50 - 1
    if e200:
        s += 0.5 * (c / e200 - 1)
    return round(s, 5)


def estimate_fill(book: OrderBook, side: Side, qty: float) -> tuple[float | None, float, float]:
    """Walk the book. Returns (average price, slippage % vs best price, filled fraction)."""
    levels = book.asks if side == Side.BUY else book.bids
    if not levels or qty <= 0:
        return None, 0.0, 0.0
    best = levels[0][0]
    left, cost = qty, 0.0
    for px, q in levels:
        take = min(left, q)
        cost += take * px
        left -= take
        if left <= 1e-12:
            break
    filled = qty - max(left, 0.0)
    if filled <= 0:
        return None, 0.0, 0.0
    avg = cost / filled
    slip = (avg / best - 1) * 100 if side == Side.BUY else (1 - avg / best) * 100
    return avg, round(slip, 4), filled / qty


@dataclass
class FundingLeg:
    symbol: str                 # market to sell on, e.g. USDTTMN or BTCTMN
    qty: float                  # base quantity to sell
    est_quote: float            # expected quote received after fees
    kind: str                   # "funding" (cash-like asset) | "rotation" (open position)
    note: str = ""


@dataclass
class FundingPlan:
    free_quote: float
    legs: list[FundingLeg] = field(default_factory=list)

    @property
    def available(self) -> float:
        return self.free_quote + sum(l.est_quote for l in self.legs)

    def to_dict(self) -> dict:
        return {"free_quote": round(self.free_quote), "available_after_funding": round(self.available),
                "sells": [l.__dict__ for l in self.legs]}


def plan_funding(*, needed_quote: float, free_quote: float, funding: list[dict],
                 rotation: list[dict], fee_rate: float, min_order_quote: float,
                 buy_score: float, rotation_margin: float) -> FundingPlan:
    """Decide what to sell to raise ``needed_quote``.

    funding:  [{"symbol", "base_free", "bid", "amount_precision"}] cash-like assets, in order
    rotation: [{"symbol", "base_free", "bid", "amount_precision", "score"}] open positions
    """
    plan = FundingPlan(free_quote)
    short = needed_quote - free_quote

    def take(src: dict, kind: str, note: str = ""):
        nonlocal short
        if short <= 0:
            return
        bid = src["bid"]
        value = src["base_free"] * bid * (1 - fee_rate)
        if value < min_order_quote:
            return
        raise_amt = min(value, max(short, min_order_quote))
        f = 10 ** src["amount_precision"]
        qty = int(raise_amt / (bid * (1 - fee_rate)) * f) / f
        qty = min(qty, src["base_free"])
        est = qty * bid * (1 - fee_rate)
        if est < min_order_quote and qty < src["base_free"]:
            return
        plan.legs.append(FundingLeg(src["symbol"], qty, est, kind, note))
        short -= est

    for src in funding:
        take(src, "funding")
    for src in sorted(rotation, key=lambda r: r["score"]):
        if short <= 0:
            break
        if src["score"] + rotation_margin < buy_score:
            take(src, "rotation", f"trend {src['score']:+.3f} vs {buy_score:+.3f}")
    return plan
