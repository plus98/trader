"""Vetoed signals are paper-traded with the live exits, and the reviewer has a pass/fail gate."""
import json

from tradebot import learning
from tradebot.config import Config
from tradebot.journal import Journal
from tradebot.models import Candle
from tradebot.strategies import build

D = 86400
T0 = 1_780_000_000 - 1_780_000_000 % D


class Ex:
    def __init__(self, candles):
        self.c = candles

    def candles(self, symbol, timeframe, start, end):
        return [c for c in self.c if start <= c.ts <= end]


def bars(closes, first_ts):
    return [Candle(first_ts + i * D, c, c * 1.01, c * 0.99, c, 1.0) for i, c in enumerate(closes)]


def cfg():
    c = Config()
    c.timeframe, c.lookback_bars = "1d", 40
    c.strategy.name, c.strategy.params = "donchian_breakout", {"entry": 20, "exit": 10, "min_adx": 0}
    c.risk.trailing_atr_mult, c.risk.fee_rate = 3.0, 0.001
    return c


def veto(j, ts, entry, stop):
    did = j.decision("AAAUSDT", "donchian_breakout", "BUY", "breakout", "vetoed", "too risky",
                     {"decision": "reject"}, {"proposed_trade": {"entry_price": entry, "stop": stop, "take_profit": None}})
    j.x("UPDATE decisions SET ts=? WHERE id=?", (ts, did))
    return did


def test_vetoed_signal_rides_the_trend_then_exits_on_the_strategy_signal(tmp_path):
    j = Journal(tmp_path / "j.db")
    flat = [100.0] * 40
    up = [100 + 2 * i for i in range(1, 31)]                 # 30 rising days: no stop, no exit
    down = [160 - 1.2 * i for i in range(1, 12)]             # slow fall: close under the 10-day low
    cs = bars(flat + up + down, T0 - 40 * D)
    signal_close = T0                                         # decision right after the 40th bar closed
    did = veto(j, signal_close + 60, entry=100.0, stop=96.0)
    c = cfg()
    # 5 days later: still open, checked but not finished
    assert learning.score_counterfactuals(Ex(cs), j, c, now=T0 + 5 * D + 100) == 0
    row = j.rows("SELECT * FROM decisions WHERE id=?", (did,))[0]
    assert row["cf_done"] == 0 and row["cf_checked"]
    # same bar again: not re-fetched
    ex = Ex(cs)
    ex.candles = lambda *a: (_ for _ in ()).throw(AssertionError("re-checked within one bar"))
    assert learning.score_counterfactuals(ex, j, c, now=T0 + 5 * D + 200) == 0
    # after the fall the paper trade closes with a profit, net of fees
    assert learning.score_counterfactuals(Ex(cs), j, c, now=T0 + 45 * D) == 1
    row = j.rows("SELECT * FROM decisions WHERE id=?", (did,))[0]
    assert row["cf_done"] == 1 and row["cf_exit"] in ("signal", "stop") and row["cf_r"] > 5
    # identical to the pure function
    full = [x for x in cs if x.ts + D <= T0 + 45 * D]
    assert (row["cf_r"], row["cf_exit"]) == learning.simulate_trade(
        full, 39, 100.0, 96.0, build("donchian_breakout", c.strategy.params), trailing_mult=3.0, fee=0.001)


def test_reviewer_gate_passes_only_if_vetoed_did_worse(tmp_path):
    j = Journal(tmp_path / "j.db")
    assert learning.calibration(j)["gate"]["status"] == "collecting"
    for i in range(30):
        did = veto(j, T0 + i, 100, 98)
        j.x("UPDATE decisions SET cf_done=1, cf_r=? WHERE id=?", (0.4, did))
        j.x("INSERT INTO closed_trades(symbol,strategy,opened_at,closed_at,qty,entry,exit,pnl,r_multiple,exit_reason) "
            "VALUES('BBBUSDT','donchian_breakout',0,1,1,1,1,?,?, 'stop')", (0.1, 0.1))
    g = learning.calibration(j)["gate"]
    assert g["status"] == "failed" and g["vetoed_avg_R"] == 0.4 and g["approved_avg_R"] == 0.1
    j.x("UPDATE closed_trades SET r_multiple=0.9")
    assert learning.calibration(j)["gate"]["status"] == "passed"
    learning.score_counterfactuals(Ex([]), j, cfg(), now=T0 + 100 * D)
    ev = [e for e in j.rows("SELECT * FROM events") if "review gate" in e["message"]]
    assert len(ev) == 1 and "PASSED" in ev[0]["message"]
    assert json.loads(j.rows("SELECT value FROM kv WHERE key='veto_gate_status'")[0]["value"]) == "passed"
