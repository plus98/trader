"""Built-in strategy library.

Each is a well-known, transparent rule set. None of them is "the" answer;
the backtester and the self-improvement loop decide which ones earn capital
on which market.
"""
from __future__ import annotations

from typing import Sequence

from .. import indicators as ind
from ..models import Action, Candle, Signal
from .base import Strategy


class EmaCross(Strategy):
    """Trend following: fast EMA crosses slow EMA, optionally only above a long trend EMA."""
    name = "ema_cross"
    defaults = {"fast": 12, "slow": 26, "trend": 200}
    param_space = {"fast": [8, 12, 20], "slow": [26, 50], "trend": [0, 100, 200]}

    @property
    def warmup(self):
        return max(self.params["slow"], self.params["trend"]) + 2

    def evaluate(self, c: Sequence[Candle]) -> Signal:
        p, cl = self.params, ind.closes(c)
        i = len(cl) - 1
        f, s = ind.ema(cl, p["fast"]), ind.ema(cl, p["slow"])
        if ind.crossed_below(f, s, i):
            return Signal(Action.SELL, self.name, f"EMA{p['fast']} crossed below EMA{p['slow']}", 0.6)
        if ind.crossed_above(f, s, i):
            if p["trend"]:
                t = ind.ema(cl, p["trend"])[i]
                if t is None or cl[i] < t:
                    return self.hold(f"bullish cross but price below EMA{p['trend']}")
            return Signal(Action.BUY, self.name, f"EMA{p['fast']} crossed above EMA{p['slow']}", 0.6)
        return self.hold()


class RsiReversion(Strategy):
    """Buy oversold dips inside an uptrend; exit when RSI recovers."""
    name = "rsi_reversion"
    defaults = {"period": 14, "oversold": 30, "exit": 55, "trend": 200}
    param_space = {"period": [7, 14], "oversold": [25, 30, 35], "exit": [50, 55, 65],
                   "trend": [0, 200]}

    @property
    def warmup(self):
        return max(self.params["period"] + 2, self.params["trend"] + 1)

    def evaluate(self, c):
        p, cl = self.params, ind.closes(c)
        i = len(cl) - 1
        r = ind.rsi(cl, p["period"])
        if r[i] is None or r[i - 1] is None:
            return self.hold()
        if r[i] >= p["exit"]:
            return Signal(Action.SELL, self.name, f"RSI {r[i]:.1f} >= {p['exit']}", 0.5)
        # trigger on RSI turning back up from oversold
        if r[i - 1] < p["oversold"] <= r[i] or (r[i] < p["oversold"] and r[i] > r[i - 1]):
            if p["trend"]:
                t = ind.ema(cl, p["trend"])[i]
                if t is None or cl[i] < t:
                    return self.hold("oversold but below trend EMA")
            return Signal(Action.BUY, self.name, f"RSI turned up from oversold ({r[i]:.1f})", 0.5)
        return self.hold()


class DonchianBreakout(Strategy):
    """Turtle-style: buy a close above the N-bar high, exit below the M-bar low."""
    name = "donchian_breakout"
    defaults = {"entry": 20, "exit": 10, "min_adx": 0}
    param_space = {"entry": [20, 40, 55], "exit": [10, 20], "min_adx": [0, 20]}

    @property
    def warmup(self):
        return max(self.params["entry"], 2 * 14 + 1) + 1

    def evaluate(self, c):
        p = self.params
        i = len(c) - 1
        hi, _ = ind.donchian(c, p["entry"])
        _, lo = ind.donchian(c, p["exit"])
        if lo[i] is not None and c[i].close < lo[i]:
            return Signal(Action.SELL, self.name, f"close below {p['exit']}-bar low", 0.6)
        if hi[i] is not None and c[i].close > hi[i]:
            if p["min_adx"]:
                a = ind.adx(c)[i]
                if a is None or a < p["min_adx"]:
                    return self.hold("breakout without trend strength")
            return Signal(Action.BUY, self.name, f"close above {p['entry']}-bar high", 0.65)
        return self.hold()


class MacdTrend(Strategy):
    """MACD line crosses its signal line, confirmed by price above a trend EMA."""
    name = "macd_trend"
    defaults = {"fast": 12, "slow": 26, "signal": 9, "trend": 100}
    param_space = {"fast": [8, 12], "slow": [21, 26], "signal": [9], "trend": [0, 100, 200]}

    @property
    def warmup(self):
        return max(self.params["slow"] + self.params["signal"], self.params["trend"]) + 2

    def evaluate(self, c):
        p, cl = self.params, ind.closes(c)
        i = len(cl) - 1
        m, s, _ = ind.macd(cl, p["fast"], p["slow"], p["signal"])
        if ind.crossed_below(m, s, i):
            return Signal(Action.SELL, self.name, "MACD crossed below signal", 0.55)
        if ind.crossed_above(m, s, i):
            if p["trend"]:
                t = ind.ema(cl, p["trend"])[i]
                if t is None or cl[i] < t:
                    return self.hold("MACD bullish but below trend EMA")
            return Signal(Action.BUY, self.name, "MACD crossed above signal", 0.55)
        return self.hold()


class BollingerReversion(Strategy):
    """Buy a close back inside the lower band after a dip below it; exit at the middle band."""
    name = "bollinger_reversion"
    defaults = {"period": 20, "k": 2.0}
    param_space = {"period": [20, 30], "k": [2.0, 2.5]}

    @property
    def warmup(self):
        return self.params["period"] + 2

    def evaluate(self, c):
        p, cl = self.params, ind.closes(c)
        i = len(cl) - 1
        mid, _, lo = ind.bollinger(cl, p["period"], p["k"])
        if mid[i] is None or lo[i - 1] is None:
            return self.hold()
        if cl[i] >= mid[i]:
            return Signal(Action.SELL, self.name, "price reached middle band", 0.4)
        if cl[i - 1] < lo[i - 1] and cl[i] > lo[i]:
            return Signal(Action.BUY, self.name, "close back inside lower band", 0.5)
        return self.hold()


class Ensemble(Strategy):
    """Votes across member strategies. BUY needs ``min_votes`` BUYs; any SELL
    from a member that has voted BUY recently is respected via ``exit_votes``."""
    name = "ensemble"
    defaults = {"members": ["ema_cross", "donchian_breakout", "macd_trend"],
                "min_votes": 2, "exit_votes": 1, "weights": {}}
    param_space = {"min_votes": [1, 2, 3], "exit_votes": [1, 2]}

    def __init__(self, **params):
        super().__init__(**params)
        from . import build  # late import to avoid cycle
        self._members = [build(m) for m in self.params["members"]]

    @property
    def warmup(self):
        return max(m.warmup for m in self._members)

    def evaluate(self, c):
        sigs = [m.evaluate(c) for m in self._members]
        w = self.params.get("weights") or {}
        buy = sum(w.get(s.strategy, 1.0) for s in sigs if s.action == Action.BUY)
        sell = sum(w.get(s.strategy, 1.0) for s in sigs if s.action == Action.SELL)
        if sell >= self.params["exit_votes"]:
            return Signal(Action.SELL, self.name, "; ".join(s.reason for s in sigs if s.action == Action.SELL),
                          min(1.0, sell / len(sigs)))
        if buy >= self.params["min_votes"]:
            return Signal(Action.BUY, self.name, "; ".join(s.reason for s in sigs if s.action == Action.BUY),
                          min(1.0, buy / len(sigs)))
        return self.hold()


ALL = [EmaCross, RsiReversion, DonchianBreakout, MacdTrend, BollingerReversion, Ensemble]
