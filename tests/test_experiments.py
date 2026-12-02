from tradebot.config import CrashReboundCfg
from tradebot.experiments import CrashRebound
from tradebot.journal import Journal
from tradebot.models import Candle, MarketStats

H = 3600
T0 = 1_780_000_000 - 1_780_000_000 % H      # an hour boundary


class FakeData:
    def __init__(self, closes):
        self.closes, self.calls = closes, []

    def candles(self, symbol, timeframe, start, end):
        self.calls.append(symbol)
        cl = self.closes[symbol]
        first = T0 - len(cl) * H                  # last bar closes at T0
        return [Candle(first + i * H, c, c, c, c, 1.0) for i, c in enumerate(cl)]


def st(sym, bid, ask, high=0.0, vol=1e6):
    return MarketStats(sym, bid, ask, (bid + ask) / 2, 1, 1, vol, 0.0, 0.0, high)


def make(tmp_path, closes):
    j = Journal(tmp_path / "j.db")
    return j, CrashRebound(j, FakeData(closes), CrashReboundCfg())


def test_crash_opens_paper_trade_and_closes_in_dollars(tmp_path):
    # TMN market falls 10% in 4h; Toman also loses 5% vs USDT during the hold
    j, x = make(tmp_path, {"AAATMN": [100, 100, 100, 100, 100, 95, 92, 90]})
    stats = {"USDTTMN": st("USDTTMN", 100_000, 100_000), "AAATMN": st("AAATMN", 89.9, 90.1, high=101, vol=1e12)}
    x.step(stats, now=T0 + 120)
    rows = j.rows("SELECT * FROM shadow_trades")
    assert len(rows) == 1 and rows[0]["entry_price"] == 90.1 and rows[0]["exit_ts"] is None
    x.step(stats, now=T0 + 300)                                   # same bar: no second scan
    assert len(j.rows("SELECT * FROM shadow_trades")) == 1
    later = {"USDTTMN": st("USDTTMN", 105_000, 105_000), "AAATMN": st("AAATMN", 99, 99.2, high=101, vol=1e12)}
    x.step(later, now=T0 + 24 * H + 200)
    r = j.rows("SELECT * FROM shadow_trades")[0]
    expected = (99 * 0.997 / (90.1 * 1.003) * (100_000 / 105_000) - 1) * 100
    assert abs(r["ret_pct"] - expected) < 1e-9
    assert x.scoreboard()["closed"] == 1


def test_markets_that_did_not_crash_cost_no_candle_call(tmp_path):
    j, x = make(tmp_path, {"BBBUSDT": [100] * 8})
    stats = {"BBBUSDT": st("BBBUSDT", 99.9, 100.1, high=101)}          # only 1% below the 24h high
    x.step(stats, now=T0 + 120)
    assert x.ex.calls == [] and not j.rows("SELECT * FROM shadow_trades")


def test_illiquid_or_wide_markets_ignored(tmp_path):
    j, x = make(tmp_path, {"CCCUSDT": [100, 100, 100, 100, 100, 80, 80, 80]})
    x.step({"CCCUSDT": st("CCCUSDT", 79, 81, high=101)}, now=T0 + 120)          # 2.5% spread
    x.step({"CCCUSDT": st("CCCUSDT", 79.9, 80, high=101, vol=100)}, now=T0 + H + 120)  # $100/day
    assert not j.rows("SELECT * FROM shadow_trades")


def test_slow_decline_is_not_a_crash(tmp_path):
    # down 12% from the 24h high but only 3% over the last 4 hours
    j, x = make(tmp_path, {"DDDUSDT": [100, 95, 92, 90.5, 90, 89.5, 89, 88]})
    x.step({"DDDUSDT": st("DDDUSDT", 87.9, 88, high=100)}, now=T0 + 120)
    assert x.ex.calls == ["DDDUSDT"] and not j.rows("SELECT * FROM shadow_trades")


def test_gate(tmp_path):
    j, x = make(tmp_path, {})
    for d in range(12):
        for k, ret in enumerate((3.0, 1.0)):
            j.x("INSERT INTO shadow_trades (name, symbol, quote, signal_ts, entry_ts, entry_price, exit_due, "
                "exit_ts, fee_rate, ret_pct) VALUES ('crash_rebound', ?, 'USDT', ?, ?, 1, 0, 1, 0.001, ?)",
                (f"S{k}USDT", T0 + d * 86400, T0 + d * 86400, ret + (d % 3) * 0.1))
    s = x.scoreboard()
    assert s["closed"] == 24 and s["days"] == 12 and not s["passed"]        # < 30 trades
    for d in range(12, 18):
        j.x("INSERT INTO shadow_trades (name, symbol, quote, signal_ts, entry_ts, entry_price, exit_due, "
            "exit_ts, fee_rate, ret_pct) VALUES ('crash_rebound', 'S0USDT', 'USDT', ?, ?, 1, 0, 1, 0.001, 2.5)",
            (T0 + d * 86400, T0 + d * 86400))
    s = x.scoreboard()
    assert s["closed"] == 30 and s["passed"] and s["t_stat"] > 2


# ---------------------------------------------------------------- gap_rebound
from tradebot.config import GapReboundCfg  # noqa: E402
from tradebot.experiments import GapRebound  # noqa: E402


def gap_agent(tmp_path, ref):
    j = Journal(tmp_path / "g.db")
    return j, GapRebound(j, FakeData({}), GapReboundCfg(lookback_h=10), ref_prices=lambda: dict(ref))


def test_gap_rebound_buys_when_unusually_cheap_and_sells_when_gap_closes(tmp_path):
    ref = {"EEE": 100.0}
    j, x = gap_agent(tmp_path, ref)
    usd = {"USDTTMN": st("USDTTMN", 100_000, 100_000)}
    # Wallex normally trades 0.5% above Binance (USDT pair) and 1% above via Toman
    for h in range(6):
        x.step({**usd, "EEEUSDT": st("EEEUSDT", 100.45, 100.55), "EEETMN": st("EEETMN", 10_100_000, 10_100_000)},
               now=T0 + h * H + 120)
    assert not j.rows("SELECT * FROM shadow_trades")
    # Wallex USDT pair drops to 2% BELOW Binance: 2.5% under its usual gap -> paper buy at the ask
    x.step({**usd, "EEEUSDT": st("EEEUSDT", 97.95, 98.05), "EEETMN": st("EEETMN", 10_100_000, 10_100_000)},
           now=T0 + 6 * H + 120)
    rows = j.rows("SELECT * FROM shadow_trades")
    assert [r["symbol"] for r in rows] == ["EEEUSDT"] and rows[0]["entry_price"] == 98.05
    # next hour the gap is back to normal -> paper sell at the bid
    x.step({**usd, "EEEUSDT": st("EEEUSDT", 100.4, 100.5), "EEETMN": st("EEETMN", 10_100_000, 10_100_000)},
           now=T0 + 7 * H + 120)
    r = j.rows("SELECT * FROM shadow_trades")[0]
    assert r["exit_price"] == 100.4
    assert abs(r["ret_pct"] - (100.4 * 0.9987 / (98.05 * 1.0013) - 1) * 100) < 1e-9


def test_gap_rebound_needs_history_and_skips_without_reference(tmp_path):
    j, x = gap_agent(tmp_path, {})
    x.step({"FFFUSDT": st("FFFUSDT", 50, 50.1)}, now=T0 + 120)          # Binance unreachable
    assert j.get("exp_gap_hist") is None
    (tmp_path / "b").mkdir()
    j, x = gap_agent(tmp_path / "b", {"FFF": 100.0})
    x.step({"FFFUSDT": st("FFFUSDT", 50, 50.1)}, now=T0 + 120)          # cheap, but no history yet
    assert not j.rows("SELECT * FROM shadow_trades")
