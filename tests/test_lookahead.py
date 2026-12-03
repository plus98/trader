"""No strategy or backtest result may depend on bars that had not closed yet, and indicator
values must not depend on how much older history happens to be loaded."""
import pytest

from tradebot import indicators as ind
from tradebot.backtest import run_backtest
from tradebot.config import RiskCfg
from tradebot.strategies import REGISTRY, build

from conftest import trend_candles

CANDLES = trend_candles(900, amp=0.03)


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_backtest_trades_do_not_change_when_future_bars_are_added(name):
    risk = RiskCfg(min_order_quote=0, max_order_quote=1e15)
    short = run_backtest(CANDLES[:600], build(name), risk, lookback=200)
    long = run_backtest(CANDLES, build(name), risk, lookback=200)
    cut = CANDLES[599].ts
    closed_before = [(t.entry_ts, t.exit_ts, round(t.pnl, 6)) for t in long.trade_list if t.exit_ts < cut]
    in_short = [(t.entry_ts, t.exit_ts, round(t.pnl, 6)) for t in short.trade_list if t.exit_ts < cut]
    assert closed_before == in_short
    assert closed_before or name == "ensemble"                        # the check must not be vacuous


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_signal_on_a_bar_ignores_later_bars_and_extra_old_history(name):
    s = build(name)
    for i in (400, 555, 700):
        with_future_cut = s.evaluate(CANDLES[:i + 1])
        less_history = s.evaluate(CANDLES[i + 1 - 350:i + 1])          # 350 bars, like the live look-back
        assert with_future_cut.action == less_history.action, f"{name} at bar {i} depends on warm-up length"


def test_atr_and_donchian_warm_up():
    full, part = ind.atr(CANDLES), ind.atr(CANDLES[750:])
    assert abs(full[-1] - part[-1]) / full[-1] < 1e-3                  # Wilder smoothing has converged after 150 bars
    assert ind.donchian(CANDLES, 20)[0][-1] == ind.donchian(CANDLES[-150:], 20)[0][-1]
