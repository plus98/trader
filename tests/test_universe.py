"""Scan-everything / trade-the-liquid-ones: universe filter, ranking, incremental candles."""
import json

from tradebot.models import Action, MarketInfo, MarketStats

from conftest import FakeLLM, _VENUE
from test_engine import _fix_clock, force_signal
from test_portfolio import TwoCoinVenue, make


def stats(sym, vol, bid=100.0, ask=100.2):
    return MarketStats(sym, bid, ask, bid, 1e9, 1e9, vol, 0.0, 50_000)


def test_universe_keeps_liquid_tight_markets_and_skips_stablecoins(tmp_path):
    v, e = make(tmp_path, {"TMN": 1e9})
    markets = {"BTCTMN": MarketInfo("BTCTMN", "BTC", "TMN", 0, 8, True, 100),
               "ETHTMN": MarketInfo("ETHTMN", "ETH", "TMN", 0, 8, True, 100),
               "SHIBTMN": MarketInfo("SHIBTMN", "SHIB", "TMN", 0, 8, True, 100),
               "USDTTMN": MarketInfo("USDTTMN", "USDT", "TMN", 0, 2, False, 300),
               "BTCUSDT": MarketInfo("BTCUSDT", "BTC", "USDT", 2, 8, True, 60000)}
    st = {"BTCTMN": stats("BTCTMN", 1e11), "ETHTMN": stats("ETHTMN", 6e9),
          "SHIBTMN": stats("SHIBTMN", 2e8),                       # too thin
          "USDTTMN": stats("USDTTMN", 5e10),                      # stablecoin: excluded
          "BTCUSDT": stats("BTCUSDT", 1e12)}                      # other quote
    e._rescan_universe(st, markets)
    assert e._universe == ["BTCTMN", "ETHTMN"]
    u = e.journal.get("universe")
    assert u["tracked"] == 3 and any(r["symbol"] == "SHIBTMN" and not r["eligible"] for r in u["rows"])


def test_only_top_ranked_signals_go_to_review_rest_recorded(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"TMN": 1e9}, llm=FakeLLM("reject", 0.9))
    e.cfg.universe.max_entries_per_bar = 1
    _fix_clock(monkeypatch, v)
    force_signal(e, Action.BUY)
    e.tick()
    d = {r["outcome"]: r for r in e.journal.rows("SELECT outcome, symbol, context FROM decisions")}
    assert set(d) == {"vetoed", "not_selected"}          # one reviewed (and vetoed), one only recorded
    ctx = json.loads(d["not_selected"]["context"])
    assert ctx["proposed_trade"]["stop"] < ctx["proposed_trade"]["entry_price"]   # scorable later
    assert len(e.llm.calls) == 1


def test_candles_are_fetched_incrementally_after_first_load(tmp_path, monkeypatch):
    v, e = make(tmp_path, {"TMN": 1e9})
    now = _fix_clock(monkeypatch, v)
    spans = []
    orig = v.candles
    v.candles = lambda sym, tf, s, en: spans.append(en - s) or orig(sym, tf, s, en)
    e._closed_candles("BTCTMN", now)
    e._closed_candles("BTCTMN", now + 3600 + 60)
    assert spans[0] > 100 * 3600 and spans[1] <= 3 * 3600   # full window first, then a sliver
