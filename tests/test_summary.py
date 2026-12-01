"""Simple dashboard data: multi-agent capital in USDT or Toman, market filter, activity effects."""
import pytest

from tradebot.dashboard.summary import Agent, summary
from tradebot.journal import Journal

NOW = 1_800_000_000


def agent_journal(path, rows, fills=(), trades=(), holdings=()):
    j = Journal(path)
    for ts, v, unit, rate in rows:
        j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn, unit, btc_usdt) VALUES(?,?,?,?,?,?,?)",
            (ts, v, 0, v, rate, unit, 60000))
    for f in fills:
        j.x("INSERT INTO fills(ts,symbol,side,qty,price,fee,client_id,kind,reason) VALUES(?,?,?,?,?,?,?,?,?)", f)
    for t in trades:
        j.x("INSERT INTO closed_trades(symbol,strategy,opened_at,closed_at,qty,entry,exit,pnl,r_multiple,exit_reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", t)
    for h in holdings:
        j.x("INSERT INTO holdings(ts,asset,qty,price,value) VALUES(?,?,?,?,?)", h)
    return j


def test_two_agents_combined_and_unit_conversion(tmp_path):
    w = agent_journal(tmp_path / "w.db", [(NOW - 3600, 100.0, "USDT", 300_000), (NOW - 60, 110.0, "USDT", 300_000)],
                      fills=[(NOW - 120, "BTCUSDT", "SELL", 0.001, 60000, 0.08, "c1", "core", "trend off")],
                      trades=[("BTCUSDT", "core_trend", NOW - 9000, NOW - 120, 0.001, 59000, 60000, 1.0, 0.1, "core: trend off")],
                      holdings=[(NOW - 60, "USDT", 110, 1, 110.0), (NOW - 60, "ETH", 0.0001, 3000, 0.3)])
    n = agent_journal(tmp_path / "n.db", [(NOW - 3600, 3_000_000.0, None, 300_000), (NOW - 60, 3_000_000.0, None, 300_000)])
    agents = [Agent("wallex", "Wallex", w), Agent("nobitex", "Nobitex", n)]
    s = summary(agents, unit="usdt", range_="1d", now=NOW)
    assert s["capital"]["start"] == pytest.approx(110) and s["capital"]["end"] == pytest.approx(120)   # 100+10, 110+10
    sell = [a for a in s["activity"] if a["kind"] == "sell"][0]
    assert sell["effect"] == pytest.approx(1.0) and sell["strategy"] == "core" and s["stats"]["realized"] == pytest.approx(1.0)
    t = summary(agents, unit="tmn", range_="1d", now=NOW)
    assert t["capital"]["end"] == pytest.approx(120 * 300_000)
    assert [x["effect"] for x in t["activity"] if x["kind"] == "sell"] == [pytest.approx(300_000)]
    assert "ETH" not in s["markets"] and "BTC" in s["markets"]        # dust left out of the filter
    only_n = summary(agents, agent="nobitex", unit="usdt", range_="1d", now=NOW)
    assert only_n["capital"]["end"] == pytest.approx(10) and only_n["activity"] == []


def test_market_filter_uses_holdings_and_filters_activity(tmp_path):
    j = agent_journal(tmp_path / "w.db", [(NOW - 7200, 100.0, "USDT", 300_000), (NOW - 60, 100.0, "USDT", 300_000)],
                      fills=[(NOW - 100, "XAUTUSDT", "BUY", 0.01, 3600, 0.05, "c2", "core", "trend on"),
                             (NOW - 90, "ETHUSDT", "BUY", 0.01, 1700, 0.02, "c3", "entry", "breakout")],
                      holdings=[(NOW - 3600, "XAUT", 0.0, 3500, 0.0), (NOW - 60, "XAUT", 0.01, 3600, 36.0)])
    s = summary([Agent("wallex", "Wallex", j)], market="XAUT", unit="usdt", range_="1d", now=NOW)
    assert [p[1] for p in s["capital"]["points"]] == [0.0, 36.0]
    assert [a["symbol"] for a in s["activity"]] == ["XAUTUSDT"]
