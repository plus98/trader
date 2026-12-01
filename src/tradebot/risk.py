"""Risk management: position sizing, exit plan, and circuit breakers.

These rules are NOT touched by self-improvement or by Claude. Claude can only
veto a trade, never enlarge it; the optimizer only tunes strategy parameters.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import RiskCfg
from .models import Position


@dataclass
class SizeDecision:
    ok: bool
    qty: float = 0.0
    stop: float = 0.0
    take_profit: float | None = None
    notional: float = 0.0
    risk_amount: float = 0.0
    reason: str = ""


def round_down(x: float, places: int) -> float:
    f = 10 ** places
    return math.floor(x * f + 1e-9) / f


class RiskManager:
    def __init__(self, cfg: RiskCfg):
        self.cfg = cfg

    def size_entry(self, *, equity: float, free_quote: float, price: float, atr: float | None,
                   amount_precision: int, fee_rate: float, min_notional: float = 0.0,
                   risk_mult: float = 1.0) -> SizeDecision:
        c = self.cfg
        if not atr or atr <= 0 or price <= 0:
            return SizeDecision(False, reason="ATR/price unavailable")
        stop = price - c.stop_atr_mult * atr
        if stop <= 0:
            return SizeDecision(False, reason="stop would be <= 0")
        per_unit = price - stop
        risk_amount = equity * c.risk_per_trade_pct / 100 * max(0.0, min(risk_mult, 1.0))
        qty = risk_amount / per_unit
        caps = {
            "risk": qty,
            "max_position_pct": equity * c.max_position_pct / 100 / price,
            "max_order_quote": c.max_order_quote / price,
            "free_balance": free_quote / (price * (1 + fee_rate + c.max_slippage_pct / 100)),
        }
        binding = min(caps, key=caps.get)
        qty = round_down(max(caps[binding], 0.0), amount_precision)
        notional = qty * price
        floor = max(c.min_order_quote, min_notional)
        if notional < floor:
            return SizeDecision(False, reason=f"order {notional:,.0f} below minimum {floor:,.0f} "
                                              f"(limited by {binding})")
        tp = price + c.take_profit_r * per_unit if c.take_profit_r > 0 else None
        return SizeDecision(True, qty=qty, stop=stop, take_profit=tp, notional=notional,
                            risk_amount=qty * per_unit, reason=f"size limited by {binding}")

    def update_trailing(self, pos: Position, high: float, atr: float | None) -> None:
        pos.highest = max(pos.highest, high)
        if self.cfg.trailing_atr_mult > 0 and atr:
            pos.stop = max(pos.stop, pos.highest - self.cfg.trailing_atr_mult * atr)

    @staticmethod
    def exit_hit(pos: Position, low: float, high: float) -> tuple[str, float] | None:
        """Checks an exit against a bar's range. Stop wins ties (conservative)."""
        if low <= pos.stop:
            return "stop", pos.stop
        if pos.take_profit is not None and high >= pos.take_profit:
            return "take_profit", pos.take_profit
        return None

    def risk_multiplier(self, *, drawdown_pct: float, consecutive_losses: int,
                        trades_since_param_change: int | None) -> tuple[float, list[str]]:
        """Scale risk down (never up). Stepped drawdown de-risking, a losing-streak cut and a
        probation period for freshly adopted strategy parameters."""
        m, why = 1.0, []
        for level, mult in sorted(self.cfg.drawdown_steps, reverse=True):
            if drawdown_pct >= level:
                m *= mult
                why.append(f"drawdown {drawdown_pct:.1f}% >= {level}% -> x{mult}")
                break
        if consecutive_losses >= self.cfg.losing_streak_cut_after:
            m *= 0.5
            why.append(f"{consecutive_losses} losses in a row -> x0.5")
        if trades_since_param_change is not None and trades_since_param_change < self.cfg.probation_trades:
            m *= 0.5
            why.append(f"new strategy params on probation ({trades_since_param_change}/"
                       f"{self.cfg.probation_trades} trades) -> x0.5")
        return m, why

    def circuit_breaker(self, *, equity_start_of_day: float, realized_today: float,
                        trades_today: int, consecutive_losses: int) -> str | None:
        c = self.cfg
        if equity_start_of_day > 0 and realized_today <= -equity_start_of_day * c.max_daily_loss_pct / 100:
            return f"daily loss limit hit ({realized_today:,.0f})"
        if trades_today >= c.max_trades_per_day:
            return f"max trades per day reached ({trades_today})"
        if consecutive_losses >= c.max_consecutive_losses:
            return f"{consecutive_losses} consecutive losses - paused (run `tradebot resume` to clear)"
        return None
