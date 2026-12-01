"""Dollar-based core allocator, Toman sweep, quote guards (fake USDT venue with daily candles)."""
import httpx
import pytest

from tradebot.config import (Config, CoreCfg, LearningCfg, ReviewCfg, RiskCfg, StrategyCfg, SweepCfg,
                             UniverseCfg)
from tradebot.engine import Engine
from tradebot.exchange.base import Exchange, ExchangeError, register
from tradebot.exchange.wallex import WallexExchange
from tradebot.journal import Journal
from tradebot.models import Balance, Candle, MarketInfo, MarketStats, OrderBook

from conftest import FakeLLM

DAY = 86400
T0 = 1_700_006_400 - (1_700_006_400 % DAY)
N = 220


def series(start, daily_ret, n=N):
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + daily_ret)
        out.append(Candle(T0 + i * DAY, o, max(o, p) * 1.001, min(o, p) * 0.999, p, 100.0))
    return out


class UsdtVenue(Exchange):
    name = "usdtfake"

    def __init__(self, btc_ret=-0.004, gold_ret=0.003):
        self.daily = {"BTCUSDT": series(80_000, btc_ret), "XAUTUSDT": series(3_000, gold_ret),
                      "ETHUSDT": series(2_000, 0.0)}
        self.px = {s: c[-1].close for s, c in self.daily.items()}
        self.px["USDTTMN"] = 300_000.0
        self.spread = 0.001
        self.halted: set[str] = set()

    def markets(self):
        def mi(sym, base, quote, pp, ap):
            return MarketInfo(sym, base, quote, pp, ap, True, self.px[sym])
        return {"BTCUSDT": mi("BTCUSDT", "BTC", "USDT", 2, 6), "XAUTUSDT": mi("XAUTUSDT", "XAUT", "USDT", 2, 5),
                "ETHUSDT": mi("ETHUSDT", "ETH", "USDT", 2, 5), "USDTTMN": mi("USDTTMN", "USDT", "TMN", 0, 2)}

    def market_stats(self):
        return {s: MarketStats(s, p * (1 - self.spread / 2), p * (1 + self.spread / 2), p, 1e6, 1e6, 1e9, 0.0,
                               50_000 if s.endswith("TMN") else 1.0) for s, p in self.px.items()}

    def candles(self, symbol, timeframe, start, end):
        return [c for c in self.daily.get(symbol, []) if start <= c.ts <= end]

    def orderbook(self, symbol):
        if symbol in self.halted:
            raise ExchangeError("trading halted by the central bank", code=423)
        p = self.px[symbol]
        return OrderBook(bids=[(p * (1 - self.spread / 2), 1e9)], asks=[(p * (1 + self.spread / 2), 1e9)])

    def balances(self):
        return {}

    def place_limit_order(self, *a, **k):
        raise ExchangeError("use PaperExchange")

    def get_order(self, cid):
        raise ExchangeError("not found", 404)

    def cancel_order(self, cid):
        return None


_V: dict = {}


@register("usdtfake")
def _factory(**kw):
    return _V["v"]


def make(tmp_path, monkeypatch, balances=None, venue=None, **core_kw):
    v = venue or UsdtVenue()
    _V["v"] = v
    now = T0 + N * DAY + 60                   # one minute after the last daily close
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now)
    cfg = Config(mode="paper", symbols=["ETHUSDT"], timeframe="1d", lookback_bars=150, data_dir=str(tmp_path),
                 strategy=StrategyCfg("ema_cross", {"trend": 0}),
                 risk=RiskCfg(min_order_quote=2, max_order_quote=10_000, max_spread_pct=5),
                 review=ReviewCfg(enabled=True), learning=LearningCfg(enabled=False),
                 universe=UniverseCfg(enabled=False, min_volume_24h_quote=15_000),
                 core=CoreCfg(enabled=True, **core_kw),
                 paper_starting_balances=balances or {"BTC": 0.002, "USDT": 10.0, "TMN": 3_000_000.0})
    cfg.exchange.name = "usdtfake"
    cfg.rates.nerkh_enabled = False
    e = Engine(cfg, live=False)
    e.llm = FakeLLM("reject")
    e.cfg.execution.fill_timeout_seconds = 0
    return v, e, now


def test_core_sells_btc_below_trend_and_buys_gold_above_trend(tmp_path, monkeypatch):
    v, e, _ = make(tmp_path, monkeypatch)
    e.tick()
    fills = e.journal.rows("SELECT symbol, side, kind FROM fills ORDER BY id")
    assert {"symbol": "BTCUSDT", "side": "SELL", "kind": "core"} in fills
    assert {"symbol": "XAUTUSDT", "side": "BUY", "kind": "core"} in fills
    pos = e.journal.positions()
    assert "BTCUSDT" not in pos and pos["XAUTUSDT"].strategy == "core_trend"
    st = e.journal.get("core_status")
    assert st["targets"] == {"XAUTUSDT": 0.3} and not st["pending"]
    gold_w = pos["XAUTUSDT"].qty * v.px["XAUTUSDT"] / st["equity"]
    assert 0.25 < gold_w <= 0.31
    # core trades don't count as losing streaks or need Claude lessons
    assert e.journal.consecutive_losses() == 0
    assert e.journal.rows("SELECT lesson_done FROM closed_trades")[0]["lesson_done"] == 1


def test_dry_run_places_nothing(tmp_path, monkeypatch):
    v, e, _ = make(tmp_path, monkeypatch, dry_run=True)
    e.tick()
    assert not e.journal.rows("SELECT * FROM fills")
    assert any("DRY RUN" in r["message"] for r in e.journal.rows("SELECT message FROM events"))
    assert e.journal.get("core_status")["orders"]


def test_core_state_only_changes_on_new_daily_close(tmp_path, monkeypatch):
    v, e, now = make(tmp_path, monkeypatch)
    e.tick()
    n = len(e.journal.rows("SELECT * FROM fills"))
    e.tick()                                        # same day: no new decision, no new orders
    assert len(e.journal.rows("SELECT * FROM fills")) == n


def test_core_positions_are_not_satellite_positions(tmp_path, monkeypatch):
    v, e, _ = make(tmp_path, monkeypatch)
    e.tick()
    assert e._satellite_count() == 0
    ctx = {"equity": 100.0, "free_quote": 50.0, "balances": e.ex.balances(), "core_reserve": 40.0}
    e._snaps["XAUTUSDT"] = {"close": v.px["XAUTUSDT"], "ema50": 1.0}
    plan = e._funding_plan("ETHUSDT", {"close": 1, "ema50": 1}, ctx, 0.0013)
    assert not any(l.symbol == "XAUTUSDT" for l in plan.legs)       # never sold to fund a satellite
    assert plan.free_quote <= 10.0 + 1e-9                           # 50 free - 40 reserved for the core


def test_backstop_stop_then_no_rebuy_until_trend_resets(tmp_path, monkeypatch):
    v, e, now = make(tmp_path, monkeypatch, catastrophic_stop_pct=10)
    e.tick()
    assert "XAUTUSDT" in e.journal.positions()
    v.px["XAUTUSDT"] *= 0.85                                         # crash through the backstop
    e.tick()
    assert "XAUTUSDT" not in e.journal.positions()
    assert e.journal.get("core_lockout:XAUTUSDT")
    # next day the daily trend is still "on" but the lockout blocks re-entry
    v.daily["XAUTUSDT"].append(Candle(T0 + N * DAY, v.px["XAUTUSDT"], v.px["XAUTUSDT"], v.px["XAUTUSDT"],
                                      v.daily["XAUTUSDT"][-1].close, 1))
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now + DAY)
    e._candle_cache.clear()
    e.tick()
    assert "XAUTUSDT" not in e.journal.positions()


def test_sweep_converts_toman_and_backs_off_when_halted(tmp_path, monkeypatch):
    v, e, now = make(tmp_path, monkeypatch, dry_run=True)
    e.cfg.sweep = SweepCfg(enabled=True, min_order_tmn=100_000)
    e._sweep_toman()
    b = e.ex.balances()
    assert b["TMN"].free < 100_000 and b["USDT"].free > 10 + 9
    assert e.journal.rows("SELECT kind FROM fills")[0]["kind"] == "sweep"
    e.ex._bal["TMN"] = 2_000_000.0
    v.halted.add("USDTTMN")
    e._sweep_toman()
    assert e.journal.get("sweep_backoff_until") > now
    assert any("not possible now" in r["message"] for r in e.journal.rows("SELECT message FROM events"))
    e._sweep_toman()                                   # still backing off: no new attempt
    assert e.journal.get("sweep_failures") == 1


def test_toman_and_dust_are_valued_in_a_usdt_account(tmp_path, monkeypatch):
    v, e, _ = make(tmp_path, monkeypatch, balances={"USDT": 10.0, "TMN": 3_000_000.0}, dry_run=True)
    e._stats = v.market_stats()
    total, rows, rate = e._account_value(e.ex.balances(), {}, v.markets())
    assert rate == 300_000 and total == pytest.approx(10 + 10)


def test_quote_guard_and_units_guard(tmp_path, monkeypatch):
    j = Journal((tmp_path / "paper").mkdir(parents=True) or tmp_path / "paper" / "journal.db")
    j.set("quote", "TMN")
    with pytest.raises(ValueError, match="migrate-quote"):
        make(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Toman amounts"):
        v = UsdtVenue()
        _V["v"] = v
        cfg = Config(mode="paper", symbols=["ETHUSDT"], data_dir=str(tmp_path / "x"),
                     risk=RiskCfg(min_order_quote=200_000))
        cfg.exchange.name = "usdtfake"
        Engine(cfg)


def test_core_weights_plus_satellite_must_fit(tmp_path):
    from tradebot.config import load_config
    p = tmp_path / "c.yaml"
    p.write_text("core: {enabled: true, assets: {BTCUSDT: 0.6, XAUTUSDT: 0.3}, satellite_max_pct: 20}\n")
    with pytest.raises(ValueError, match="exceed 100%"):
        load_config(p)


def test_wallex_daily_paging_respects_399_cap():
    def h(req):
        q = dict(req.url.params)
        assert q["resolution"] == "D"
        t = list(range(int(q["from"]) - int(q["from"]) % DAY, int(q["to"]) + 1, DAY))[-399:]   # Wallex cap
        n = len(t)
        return httpx.Response(200, json={"s": "ok", "t": t, "o": ["1"] * n, "h": ["1"] * n, "l": ["1"] * n,
                                         "c": ["1"] * n, "v": ["1"] * n})
    ex = WallexExchange(transport=httpx.MockTransport(h))
    out = ex.candles("BTCUSDT", "1d", 0, 1000 * DAY - 1)
    assert len(out) == 1000          # no days silently dropped between pages


def test_migrate_quote_is_explicit_idempotent_and_keeps_history(tmp_path):
    from tradebot.models import Position
    j = Journal(tmp_path / "j.db")
    j.set("quote", "TMN")
    j.save_position(Position("BTCTMN", 0.0025, 18e9, 17e9, None, 18e9, 0, "adopted"))
    j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn) VALUES(1, 0, 0, 49000000, 296000)")
    j.set("last_bar:BTCTMN", 123)
    j.set("sod", {"day": 1, "equity": 49e6})
    plan = j.migrate_quote("USDT", dry_run=True)
    assert plan[0] == "DRY RUN" and j.get("quote") == "TMN" and "BTCTMN" in j.positions()
    j.migrate_quote("USDT", dry_run=False)
    assert j.get("quote") == "USDT" and not j.positions()
    assert j.get("equity_peak") == pytest.approx(49e6 / 296000)
    assert j.get("last_bar:BTCTMN") is None and j.get("sod") is None
    assert j.rows("SELECT COUNT(*) n FROM equity")[0]["n"] == 1             # history kept
    assert "nothing to do" in j.migrate_quote("USDT", dry_run=False)[0]
