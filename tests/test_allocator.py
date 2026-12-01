"""Core trend allocator (pure rules) and the research harness."""
import json
import math

import httpx
import pytest

from tradebot.allocator import rebalance_orders, replay_state, target_weights, trend_state
from tradebot.journal import Journal
from tradebot.research import (core_weights_fn, deflated_sharpe, load_daily, log_trial, lookahead_ok,
                               report, simulate, trial_count)


def test_trend_state_hysteresis():
    base = [100.0] * 100
    assert trend_state(base[:50], 100, 0.02, None) is None           # not enough history
    assert trend_state(base + [103], 100, 0.02, False) is True       # > SMA x 1.02
    assert trend_state(base + [101], 100, 0.02, False) is False      # inside band keeps state
    assert trend_state(base + [101], 100, 0.02, True) is True
    assert trend_state(base + [97], 100, 0.02, True) is False        # < SMA x 0.98


def test_replay_matches_stepwise():
    closes = [100 + 10 * math.sin(i / 9) + i * 0.05 for i in range(400)]
    st = None
    for i in range(len(closes)):
        st = trend_state(closes[: i + 1], 50, 0.02, st)
    assert replay_state(closes, 50, 0.02) == st


def test_rebalance_sells_first_skips_small_and_respects_drift():
    tw = target_weights({"BTCUSDT": False, "XAUTUSDT": True}, {"BTCUSDT": 0.5, "XAUTUSDT": 0.3})
    assert tw == {"XAUTUSDT": 0.3}
    orders = rebalance_orders({"BTCUSDT": 95.0, "XAUTUSDT": 0.0}, tw, equity=100, drift=0.10, min_order=2)
    assert [(o.symbol, o.side) for o in orders] == [("BTCUSDT", "SELL"), ("XAUTUSDT", "BUY")]
    assert orders[0].value == 95 and orders[1].value == pytest.approx(30)
    # within drift: nothing to do
    assert rebalance_orders({"XAUTUSDT": 35.0}, tw, 100, 0.10, 2) == []
    # dust below the minimum order is left alone
    assert rebalance_orders({"BTCUSDT": 1.0}, {}, 100, 0.10, 2) == []


def test_simulator_costs_and_report():
    days = list(range(19000, 19400))
    closes = {"A": [100.0 * (1.001 ** i) for i in range(400)]}
    hold = simulate(days, closes, lambda i, w: {"A": 1.0}, cost=0.01)
    assert hold["trades"] == 1                               # one entry, then held
    r = report(hold)
    expected = (1 - 0.01) * 1.001 ** 398
    assert hold["curve"][-1][1] == pytest.approx(expected, rel=1e-9)
    assert r["max_dd_pct"] == 0 and r["trades_per_year"] > 0


def test_core_weights_fn_trades_rarely_on_a_trend():
    days = list(range(19000, 19600))
    up = [100 * 1.002 ** i for i in range(300)] + [100 * 1.002 ** 300 * 0.997 ** i for i in range(300)]
    closes = {"BTCUSDT": up}
    sim = simulate(days, closes, core_weights_fn(closes, {"BTCUSDT": 0.5}, 100, 0.02, 0.10), cost=0.002)
    assert 1 <= sim["trades"] <= 4        # in on the way up, out on the way down


def test_deflated_sharpe_penalises_many_trials():
    import random
    rng = random.Random(7)
    rets = [rng.gauss(0.0006, 0.01) for _ in range(1000)]       # weak edge, like real strategies
    one, many = deflated_sharpe(rets, 1), deflated_sharpe(rets, 500)
    assert 0 <= many < one <= 1 and one > 0.7 and many < 0.5


def test_lookahead_detector():
    sma_sig = lambda data, i: sum(data[i - 9:i + 1]) / 10 < data[i]
    peek = lambda data, i: (data[i + 1] if i + 1 < len(data) else data[i]) > data[i]
    closes = [100 + math.sin(k / 3) * 5 for k in range(300)]
    assert lookahead_ok(sma_sig, closes)
    assert not lookahead_ok(peek, closes)


def test_load_daily_caches_and_drops_forming_bar(tmp_path):
    calls = []

    def h(req):
        calls.append(req)
        start = int(req.url.params["startTime"])
        return httpx.Response(200, json=[[start + k * 86400000, "1", "1", "1", str(100 + k), "1"] for k in range(3)])
    d = load_daily("BTCUSDT", start="2024-01-01", cache_dir=tmp_path, transport=httpx.MockTransport(h))
    assert len(d) == 3 and min(d.values()) == 100
    load_daily("BTCUSDT", cache_dir=tmp_path, transport=httpx.MockTransport(h))
    assert len(calls) == 1                                    # served from cache
    assert json.loads((tmp_path / "BTCUSDT_1d.json").read_text())["symbol"] == "BTCUSDT"


def test_trial_log(tmp_path):
    j = Journal(tmp_path / "s.db")
    log_trial(j, "core", {"sma": 100}, {"cagr_pct": 30, "max_dd_pct": 20, "sharpe": 1.2, "trades_per_year": 5}, 0.002)
    log_trial(j, "core", {"sma": 100}, {"cagr_pct": 30}, 0.0045)
    log_trial(j, "core", {"sma": 150}, {"cagr_pct": 28}, 0.002)
    assert trial_count(j, "core") == 2
