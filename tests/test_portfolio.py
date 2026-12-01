"""Portfolio management: adoption, funding from USDT, rotation, slippage guard."""
import pytest

from tradebot.config import Config, LearningCfg, PortfolioCfg, ReviewCfg, RiskCfg, StrategyCfg
from tradebot.engine import Engine
from tradebot.models import Action, MarketInfo, OrderBook, Side
from tradebot.portfolio import estimate_fill, plan_funding, trend_score

from conftest import FakeLLM, FakeVenue, _VENUE
from test_engine import _fix_clock, force_signal


def test_estimate_fill_walks_book():
    b = OrderBook(bids=[(99, 1)], asks=[(100, 1), (110, 1)])
    avg, slip, filled = estimate_fill(b, Side.BUY, 2)
    assert avg == 105 and slip == pytest.approx(5.0) and filled == 1.0
    assert estimate_fill(b, Side.BUY, 4)[2] == 0.5


def test_trend_score_sign():
    assert trend_score({"close": 110, "ema50": 100, "ema200": 100}) > 0
    assert trend_score({"close": 90, "ema50": 100, "ema200": 100}) < 0


def test_plan_funding_prefers_cash_then_weakest_rotation():
    plan = plan_funding(needed_quote=1_000_000, free_quote=100_000,
                        funding=[{"symbol": "USDTTMN", "base_free": 1.0, "bid": 300_000, "amount_precision": 2}],
                        rotation=[{"symbol": "AAA", "base_free": 10, "bid": 100_000, "amount_precision": 4, "score": 0.05},
                                  {"symbol": "BBB", "base_free": 10, "bid": 100_000, "amount_precision": 4, "score": -0.03}],
                        fee_rate=0.003, min_order_quote=50_000, buy_score=0.04, rotation_margin=0.02)
    kinds = [(l.kind, l.symbol) for l in plan.legs]
    assert kinds[0] == ("funding", "USDTTMN")
    assert ("rotation", "BBB") in kinds and ("rotation", "AAA") not in kinds   # AAA is stronger
    assert plan.available >= 1_000_000 * 0.99


class TwoCoinVenue(FakeVenue):
    def markets(self):
        p = self.now_price
        return {"BTCTMN": MarketInfo("BTCTMN", "BTC", "TMN", 0, 8, True, p),
                "ETHTMN": MarketInfo("ETHTMN", "ETH", "TMN", 0, 8, True, p),
                "USDTTMN": MarketInfo("USDTTMN", "USDT", "TMN", 0, 2, False, 300.0),
                "BTCUSDT": MarketInfo("BTCUSDT", "BTC", "USDT", 2, 8, True, 1.0)}

    def orderbook(self, symbol):
        if symbol == "USDTTMN":
            return OrderBook(bids=[(299.0, 1e9)], asks=[(301.0, 1e9)])
        return super().orderbook(symbol)


def make(tmp_path, balances, llm=None):
    v = TwoCoinVenue()
    _VENUE["v"] = v
    cfg = Config(mode="paper", symbols=["BTCTMN", "ETHTMN"], timeframe="1h", lookback_bars=300,
                 data_dir=str(tmp_path), strategy=StrategyCfg("ema_cross", {"trend": 0}),
                 risk=RiskCfg(min_order_quote=1000, max_spread_pct=5, max_order_quote=1e15,
                              max_position_pct=100, risk_per_trade_pct=50),
                 review=ReviewCfg(enabled=True), learning=LearningCfg(enabled=False),
                 portfolio=PortfolioCfg(rotation_margin=-1.0),   # always allow rotation in this test
                 paper_starting_balances=balances)
    cfg.exchange.name = "fake"
    e = Engine(cfg, live=False)
    e.llm = llm or FakeLLM()
    e.cfg.execution.fill_timeout_seconds = 0
    return v, e


def test_existing_coins_are_adopted_with_wide_stop(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"BTC": 10.0, "TMN": 50.0})
    _fix_clock(monkeypatch, v)
    force_signal(e, Action.HOLD)
    e.tick()
    pos = e.journal.positions()["BTCTMN"]
    assert pos.strategy == "adopted" and pos.qty == 10.0 and pos.take_profit is None
    assert pos.stop < pos.entry_price
    atr = e._snaps["BTCTMN"]["atr14"]
    assert pos.stop == pytest.approx(pos.entry_price - 3.0 * atr, rel=1e-6)   # not tightened on adoption
    assert "ETHTMN" not in e.journal.positions()


def test_entry_funded_by_selling_usdt(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"USDT": 1000.0, "TMN": 0.0})
    _fix_clock(monkeypatch, v)
    force_signal(e, Action.BUY)
    e.tick()
    fills = e.journal.rows("SELECT symbol, side, kind FROM fills ORDER BY id")
    assert fills[0] == {"symbol": "USDTTMN", "side": "SELL", "kind": "funding"}
    assert any(f["kind"] == "entry" for f in fills)
    ctx = e.journal.rows("SELECT context FROM decisions WHERE outcome='executed'")
    assert ctx and "funding_plan" in ctx[0]["context"]


def test_rotation_sells_weaker_position_to_buy(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"BTC": 10.0, "TMN": 0.0})
    _fix_clock(monkeypatch, v)
    force_signal(e, Action.HOLD)
    e.tick()                                    # adopt BTC, record snapshots
    assert "BTCTMN" in e.journal.positions()
    for k in list(e.journal.rows("SELECT key FROM kv WHERE key LIKE 'last_bar:%'")):
        e.journal.x("DELETE FROM kv WHERE key=?", (k["key"],))   # make ETH see a fresh bar
    force_signal(e, Action.BUY)
    e.tick()
    kinds = [r["kind"] for r in e.journal.rows("SELECT kind FROM fills ORDER BY id")]
    assert "entry" in kinds
    closed = e.journal.rows("SELECT exit_reason FROM closed_trades")
    assert closed and closed[0]["exit_reason"].startswith("rotation")
    assert "ETHTMN" in e.journal.positions()


def test_thin_book_blocks_entry(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"TMN": 1e9})
    v.depth = 0.01
    _fix_clock(monkeypatch, v)
    force_signal(e, Action.BUY)
    e.tick()
    d = e.journal.rows("SELECT outcome, detail FROM decisions")
    assert d and all(x["outcome"] == "risk_blocked" and "thin" in x["detail"] for x in d)
