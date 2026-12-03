import json

import httpx
import pytest

from tradebot import indicators as ind
from tradebot.backtest import run_backtest
from tradebot.config import RiskCfg
from tradebot.exchange.base import aggregate, closed_only
from tradebot.exchange.paper import PaperExchange
from tradebot.exchange.wallex import WallexExchange, fmt_decimal
from tradebot.learning import simulate_trade
from tradebot.models import Action, Candle, Position, Side, Signal
from tradebot.risk import RiskManager
from tradebot.signals.service import score_call
from tradebot.strategies import REGISTRY, build
from tradebot.strategies.base import Strategy

from conftest import trend_candles


# ------------------------------------------------------------- indicators
def test_sma_ema_basic():
    v = [1, 2, 3, 4, 5]
    assert ind.sma(v, 3) == [None, None, 2, 3, 4]
    e = ind.ema(v, 3)
    assert e[2] == 2 and e[3] == pytest.approx(3.0) and e[4] == pytest.approx(4.0)


def test_rsi_extremes():
    up = list(range(1, 40))
    assert ind.rsi(up)[-1] == 100.0
    down = list(range(40, 1, -1))
    assert ind.rsi(down)[-1] == pytest.approx(0.0)


def test_atr_constant_range():
    c = [Candle(i, 10, 11, 9, 10, 1) for i in range(30)]
    assert ind.atr(c)[-1] == pytest.approx(2.0)


def test_adx_strong_trend_is_high():
    c = [Candle(i, 100 + i, 101 + i, 99.5 + i, 100.8 + i, 1) for i in range(80)]
    assert ind.adx(c)[-1] > 50


def test_donchian_excludes_current_bar():
    c = [Candle(i, 1, i + 1, 0.5, 1, 1) for i in range(5)]
    hi, _ = ind.donchian(c, 3)
    assert hi[4] == 4  # max high of bars 1..3


# --------------------------------------------------------------- candles
def test_aggregate_and_closed_only():
    c = [Candle(3600 * 10 + 60 * i, i, i + 1, i - 1, i + 0.5, 1) for i in range(120)]
    agg = aggregate(c, 3600)
    assert len(agg) == 2 and agg[0].open == 0 and agg[0].close == 59.5 and agg[0].volume == 60
    assert agg[0].high == 60 and agg[0].low == -1
    assert closed_only(agg, "1h", now=3600 * 11 + 30)[-1].ts == 3600 * 10


# ------------------------------------------------------------------ risk
def test_sizing_respects_every_cap():
    r = RiskManager(RiskCfg(risk_per_trade_pct=1, max_position_pct=25, max_order_quote=1_000_000,
                            min_order_quote=1000, stop_atr_mult=2))
    d = r.size_entry(equity=100_000_000, free_quote=100_000_000, price=1000, atr=10,
                     amount_precision=4, fee_rate=0.002)
    assert d.ok and d.notional <= 1_000_000 + 1e-6 and "max_order_quote" in d.reason
    assert d.stop == pytest.approx(980)


def test_sizing_rejects_dust_and_scales_down():
    r = RiskManager(RiskCfg(min_order_quote=500_000))
    assert not r.size_entry(equity=1_000_000, free_quote=100_000, price=100, atr=1,
                            amount_precision=2, fee_rate=0.002).ok
    full = r.size_entry(equity=1e9, free_quote=1e9, price=100, atr=1, amount_precision=2, fee_rate=0)
    half = r.size_entry(equity=1e9, free_quote=1e9, price=100, atr=1, amount_precision=2, fee_rate=0,
                        risk_mult=0.5)
    assert half.risk_amount <= full.risk_amount


def test_risk_multiplier_steps():
    r = RiskManager(RiskCfg())
    m, why = r.risk_multiplier(drawdown_pct=11, consecutive_losses=3, trades_since_param_change=0)
    assert m == pytest.approx(0.5 * 0.5 * 0.5) and len(why) == 3
    assert r.risk_multiplier(drawdown_pct=0, consecutive_losses=0, trades_since_param_change=None)[0] == 1


def test_stop_beats_target_and_trailing_only_rises():
    r = RiskManager(RiskCfg(trailing_atr_mult=2))
    p = Position("X", 1, 100, 95, 110, 100, 0, "s")
    assert r.exit_hit(p, low=94, high=111) == ("stop", 95)
    r.update_trailing(p, high=120, atr=5)
    assert p.stop == 110
    r.update_trailing(p, high=105, atr=50)
    assert p.stop == 110


def test_circuit_breakers():
    r = RiskManager(RiskCfg(max_daily_loss_pct=3, max_trades_per_day=2, max_consecutive_losses=4))
    assert "daily loss" in r.circuit_breaker(equity_start_of_day=100, realized_today=-3.5,
                                             trades_today=0, consecutive_losses=0)
    assert r.circuit_breaker(equity_start_of_day=100, realized_today=0, trades_today=1,
                             consecutive_losses=0) is None


# -------------------------------------------------------------- backtest
class Scripted(Strategy):
    name = "scripted"
    defaults = {"buy_at": 0, "sell_at": 0}

    @property
    def warmup(self):
        return 20

    def evaluate(self, c):
        ts = c[-1].ts
        if ts == self.params["buy_at"]:
            return Signal(Action.BUY, self.name, "scripted buy")
        if ts == self.params["sell_at"]:
            return Signal(Action.SELL, self.name, "scripted sell")
        return self.hold()


def test_backtest_fills_next_open_with_costs():
    c = [Candle(i, 100 + i, 100.5 + i, 99.5 + i, 100 + i, 1) for i in range(60)]
    cfg = RiskCfg(risk_per_trade_pct=1, max_position_pct=100, max_order_quote=1e12, min_order_quote=0,
                  stop_atr_mult=5, take_profit_r=0, trailing_atr_mult=0, fee_rate=0.001, max_slippage_pct=0.2)
    res = run_backtest(c, Scripted(buy_at=30, sell_at=40), cfg, starting_equity=1_000_000)
    assert res.trades == 1
    t = res.trade_list[0]
    assert t.entry == pytest.approx(131 * 1.001)    # next open + half of max slippage
    assert t.exit == pytest.approx(141 * 0.999)
    expected = t.qty * t.exit * 0.999 - t.qty * t.entry * 1.001
    assert t.pnl == pytest.approx(expected, rel=1e-9)


def test_backtest_gap_through_stop_fills_at_open():
    c = [Candle(i, 100, 101, 99, 100, 1) for i in range(40)]
    c[31] = Candle(31, 80, 81, 79, 80, 1)  # gap down far below any stop
    cfg = RiskCfg(max_position_pct=100, max_order_quote=1e12, min_order_quote=0, fee_rate=0,
                  max_slippage_pct=0, take_profit_r=0, trailing_atr_mult=0)
    res = run_backtest(c, Scripted(buy_at=29), cfg, starting_equity=1_000_000)
    assert res.trade_list[0].exit_reason == "stop" and res.trade_list[0].exit == pytest.approx(80)


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_every_strategy_runs(name):
    s = build(name)
    res = run_backtest(trend_candles(500), s, RiskCfg(min_order_quote=0), lookback=300)
    assert res.bars > 0 and res.max_drawdown_pct >= 0


def test_strategy_rejects_unknown_param():
    with pytest.raises(ValueError):
        build("ema_cross", {"nope": 1})


# ------------------------------------------------------------ wallex api
def _wallex(handler):
    return WallexExchange(api_key="k", transport=httpx.MockTransport(handler))


def test_wallex_candles_paging_and_aggregation():
    seen = []

    def h(req):
        q = dict(req.url.params)
        seen.append(q)
        assert q["resolution"] == "60"
        t = list(range(int(q["from"]) - int(q["from"]) % 3600, int(q["to"]) + 1, 3600))
        n = len(t)
        return httpx.Response(200, json={"s": "ok", "t": t, "o": ["1"] * n, "h": ["2"] * n,
                                         "l": ["0.5"] * n, "c": ["1.5"] * n, "v": ["3"] * n})

    ex = _wallex(h)
    out = ex.candles("BTCTMN", "4h", 0, 3600 * 24 * 30 - 1)
    assert len(seen) > 1                      # paged
    assert len(out) == 30 * 6 and out[0].volume == 12


def test_wallex_errors_and_orderbook_sorting():
    def h(req):
        if req.url.path == "/v1/depth":
            return httpx.Response(200, json={"result": {
                "ask": [{"price": 12, "quantity": 1}, {"price": 11, "quantity": 2}],
                "bid": [{"price": 9, "quantity": 1}, {"price": 10, "quantity": 2}]}})
        return httpx.Response(401, json={"success": False, "code": 401, "message": "bad key", "result": {}})

    ex = _wallex(h)
    b = ex.orderbook("X")
    assert b.best_ask == 11 and b.best_bid == 10
    with pytest.raises(Exception, match="bad key"):
        ex.balances()


def test_wallex_place_order_body_and_parse():
    bodies = []

    def h(req):
        if req.url.path == "/hector/web/v1/markets":
            return httpx.Response(200, json={"result": {"markets": [
                {"symbol": "BTCTMN", "base_asset": "BTC", "quote_asset": "TMN", "is_spot": True,
                 "price_precision": 0, "amount_precision": 6, "price": "100"}]}})
        bodies.append(json.loads(req.content))
        return httpx.Response(201, json={"success": True, "result": {
            "clientOrderId": "c1", "symbol": "BTCTMN", "side": "BUY", "type": "LIMIT", "price": "1001",
            "origQty": "0.123456", "executedQty": "0.1", "executedSum": "100.1", "active": False,
            "status": "FILLED", "fee": "0.0002"}})

    o = _wallex(h).place_limit_order("BTCTMN", Side.BUY, 0.1234567, 1000.4, "c1")
    assert bodies[0] == {"symbol": "BTCTMN", "side": "BUY", "type": "LIMIT", "quantity": "0.123456",
                         "price": "1001", "client_id": "c1"}
    assert o.executed_qty == 0.1 and o.avg_price == pytest.approx(1001) and not o.active


def test_fmt_decimal_no_scientific_notation():
    assert fmt_decimal(0.00000123, 8) == "0.00000123"
    assert fmt_decimal(18092828034.7, 0) == "18092828034"


# ------------------------------------------------------------------ paper
def test_paper_walks_book_and_caps_price(venue, tmp_path):
    p = PaperExchange(venue, "TMN", 1_000_000_000, 0.002, tmp_path / "b.json")
    px = venue.now_price
    o = p.place_limit_order("BTCTMN", Side.BUY, 1.0, px * 1.01, "a")
    assert o.executed_qty == 1.0 and not o.active
    assert p.balances()["BTC"].free == 1.0
    o2 = p.place_limit_order("BTCTMN", Side.SELL, 1.0, px * 2, "b")  # limit above bid: no fill
    assert o2.executed_qty == 0 and o2.status == "CANCELED"


# ---------------------------------------------------------------- scoring
def test_score_call_and_simulate_r():
    bars = [Candle(0, 100, 104, 99, 103, 1), Candle(1, 103, 111, 102, 110, 1)]
    s = {"price_at_signal": 100, "direction": "long", "targets": json.dumps([110]), "stop": 95,
         "levels_ok": 1}
    assert score_call(s, bars)[0] == "win"
    s["levels_ok"] = 0  # levels in another currency: fall back to the price move
    assert score_call(s, bars) == ("win", 10.0)
    sig = [Candle(-1, 100, 100, 100, 100, 1)]                       # signal bar, then the two bars above
    assert simulate_trade(sig + bars, 0, entry=100, stop=98, tp=106) == (3.0, "take_profit")
    assert simulate_trade(sig + bars, 0, entry=100, stop=99.5, tp=106) == (-1.0, "stop")
    assert simulate_trade(sig + bars, 0, entry=100, stop=90) is None             # still open
    # fees on both sides lower R; a gap below the stop fills at the open
    gap = sig + [Candle(0, 95, 96, 94, 95, 1)]
    r, how = simulate_trade(gap, 0, entry=100, stop=98, fee=0.001)
    assert how == "stop" and abs(r - (95 * 0.999 - 100 * 1.001) / 2) < 1e-3


def test_wallex_error_includes_specific_reason():
    def h(req):
        return httpx.Response(422, json={"message": "invalid input", "success": False, "code": 422,
                                         "result": {"symbol": ["orders in USDTTMN are not possible"]}})
    with pytest.raises(Exception, match="USDTTMN are not possible"):
        _wallex(h).orderbook("USDTTMN")
