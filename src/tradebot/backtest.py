"""Bar-by-bar backtester using the same RiskManager as live trading.

Conventions (chosen to be pessimistic rather than flattering):
  * signals are computed on a CLOSED bar and filled at the NEXT bar's open
  * every fill pays fee + slippage
  * if a bar touches both stop and take-profit, the stop is assumed first
  * a gap through the stop fills at the (worse) open
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from . import indicators as ind
from .config import RiskCfg
from .exchange.base import TIMEFRAMES
from .models import Action, Candle, Position
from .risk import RiskManager
from .strategies import Strategy


@dataclass
class Trade:
    entry_ts: int
    exit_ts: int
    entry: float
    exit: float
    qty: float
    pnl: float
    r_multiple: float
    exit_reason: str
    entry_reason: str


@dataclass
class Result:
    strategy: str
    bars: int
    start_ts: int
    end_ts: int
    total_return_pct: float
    buy_hold_pct: float
    max_drawdown_pct: float
    trades: int
    win_rate: float
    profit_factor: float
    avg_r: float
    sharpe: float
    exposure_pct: float
    score: float
    trade_list: list[Trade] = field(default_factory=list)
    equity_curve: list[tuple[int, float]] = field(default_factory=list)

    def summary(self) -> dict:
        d = asdict(self)
        d.pop("trade_list")
        d.pop("equity_curve")
        return d


def score_of(total_return_pct: float, max_dd_pct: float, trades: int, min_trades: int = 3) -> float:
    """Return-over-drawdown, heavily discounted when there are too few trades to trust."""
    s = total_return_pct / max(max_dd_pct, 2.0)
    if trades < min_trades:
        s *= trades / min_trades
    return round(s, 4)


def run_backtest(candles: list[Candle], strategy: Strategy, risk_cfg: RiskCfg, *,
                 timeframe: str = "1h", starting_equity: float = 100_000_000,
                 fee_rate: float | None = None, lookback: int = 400,
                 amount_precision: int = 8, start_index: int | None = None) -> Result:
    risk = RiskManager(risk_cfg)
    fee = risk_cfg.fee_rate if fee_rate is None else fee_rate
    slip = risk_cfg.max_slippage_pct / 100 / 2   # assume half the max slippage on average
    atr = ind.atr(candles)
    cash = starting_equity
    pos: Position | None = None
    pending: tuple[Action, str] | None = None
    trades: list[Trade] = []
    curve: list[tuple[int, float]] = []
    entry_reason = ""
    bars_in = 0
    first = max(strategy.warmup, 15) if start_index is None else max(start_index, 15)
    window = max(lookback, strategy.warmup + 5)

    def close(i: int, price: float, reason: str):
        nonlocal cash, pos
        px = price * (1 - slip)
        proceeds = pos.qty * px * (1 - fee)
        cost = pos.qty * pos.entry_price + pos.entry_fee
        pnl = proceeds - cost
        r = pnl / (pos.risk_per_unit * pos.qty) if pos.risk_per_unit else 0.0
        trades.append(Trade(pos.opened_at, candles[i].ts, pos.entry_price, px, pos.qty, pnl, r,
                            reason, entry_reason))
        cash += proceeds
        pos = None

    for i in range(first, len(candles)):
        bar = candles[i]
        # 1) fill pending orders at this bar's open
        if pending:
            action, why = pending
            pending = None
            if action == Action.SELL and pos:
                close(i, bar.open, "signal")
            elif action == Action.BUY and not pos:
                px = bar.open * (1 + slip)
                equity = cash
                d = risk.size_entry(equity=equity, free_quote=cash, price=px, atr=atr[i - 1],
                                    amount_precision=amount_precision, fee_rate=fee)
                if d.ok:
                    entry_fee = d.qty * px * fee
                    cash -= d.qty * px + entry_fee
                    pos = Position(symbol="BT", qty=d.qty, entry_price=px, stop=d.stop,
                                   take_profit=d.take_profit, highest=px, opened_at=bar.ts,
                                   strategy=strategy.name, entry_fee=entry_fee,
                                   risk_per_unit=px - d.stop)
                    entry_reason = why
        # 2) intrabar exits
        if pos:
            bars_in += 1
            hit = risk.exit_hit(pos, bar.low, bar.high)
            if hit:
                kind, level = hit
                fill = min(level, bar.open) if kind == "stop" else max(level, bar.open)
                close(i, fill, kind)
            else:
                risk.update_trailing(pos, bar.high, atr[i])
        # 3) signal on the closed bar
        sig = strategy.evaluate(candles[max(0, i - window + 1): i + 1])
        if sig.action == Action.SELL and pos:
            pending = (Action.SELL, sig.reason)
        elif sig.action == Action.BUY and not pos:
            pending = (Action.BUY, sig.reason)
        equity = cash + (pos.qty * bar.close if pos else 0.0)
        curve.append((bar.ts, equity))

    if pos:  # mark-to-market exit at the last close
        close(len(candles) - 1, candles[-1].close, "end")
        curve[-1] = (candles[-1].ts, cash)

    return _metrics(strategy.describe(), candles, first, curve, trades, starting_equity,
                    bars_in, timeframe)


def _metrics(name, candles, first, curve, trades, start_eq, bars_in, timeframe) -> Result:
    if not curve:
        return Result(name, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    end_eq = curve[-1][1]
    peak, mdd = -math.inf, 0.0
    for _, e in curve:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak * 100 if peak > 0 else 0)
    rets = [curve[k][1] / curve[k - 1][1] - 1 for k in range(1, len(curve)) if curve[k - 1][1] > 0]
    sharpe = 0.0
    if len(rets) > 2:
        mu = sum(rets) / len(rets)
        sd = (sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5
        bars_per_year = 365 * 86400 / TIMEFRAMES.get(timeframe, 3600)
        sharpe = mu / sd * math.sqrt(bars_per_year) if sd > 0 else 0.0
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [-t.pnl for t in trades if t.pnl <= 0]
    total_ret = (end_eq / start_eq - 1) * 100
    bh = (candles[-1].close / candles[first].open - 1) * 100 if first < len(candles) else 0.0
    return Result(
        strategy=name, bars=len(curve), start_ts=curve[0][0], end_ts=curve[-1][0],
        total_return_pct=round(total_ret, 3), buy_hold_pct=round(bh, 3),
        max_drawdown_pct=round(mdd, 3), trades=len(trades),
        win_rate=round(len(wins) / len(trades), 3) if trades else 0.0,
        profit_factor=round(sum(wins) / sum(losses), 3) if losses and sum(losses) > 0
        else (float("inf") if wins else 0.0),
        avg_r=round(sum(t.r_multiple for t in trades) / len(trades), 3) if trades else 0.0,
        sharpe=round(sharpe, 3), exposure_pct=round(bars_in / len(curve) * 100, 2),
        score=score_of(total_ret, mdd, len(trades)),
        trade_list=trades, equity_curve=curve,
    )
