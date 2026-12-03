import json
import sqlite3

import httpx

from tradebot.blocks import EventBlocks, delisted_assets
from tradebot.derivlog import DerivLog

NOW = 1_796_300_000


def test_delisting_titles():
    assert delisted_assets("Binance Will Delist ABC, DEF and GHI on 2026-11-20") == ["ABC", "DEF", "GHI"]
    assert delisted_assets("Binance Will Delist 1000SATS on 2026-11-20") == ["1000SATS"]
    assert delisted_assets("Notice of Removal of Spot Trading Pairs - 2026-11-20") == []
    assert delisted_assets("Binance Futures Will Delist PTBUSDT and MITOUSDT USDⓈ-M Perpetual Contracts") == []
    assert delisted_assets("Binance Will Delist Margin Pairs ABC on 2026-11-20") == []


def binance(req: httpx.Request) -> httpx.Response:
    if "get-products" in req.url.path:
        return httpx.Response(200, json={"data": [
            {"b": "ZIL", "q": "USDT", "tags": ["Monitoring", "pos"]}, {"b": "ZIL", "q": "BTC", "tags": ["Monitoring"]},
            {"b": "NEWC", "q": "USDT", "tags": ["newListing"]}, {"b": "ETH", "q": "USDT", "tags": ["pos"]}]})
    return httpx.Response(200, json={"data": {"catalogs": [{"articles": [
        {"releaseDate": (NOW - 5 * 86400) * 1000, "title": "Binance Will Delist DEAD and GONE on 2026-12-10"},
        {"releaseDate": (NOW - 90 * 86400) * 1000, "title": "Binance Will Delist OLD on 2026-09-10"},
        {"releaseDate": (NOW - 86400) * 1000, "title": "Notice of Removal of Spot Trading Pairs - 2026-12-02"}]}]}})


def test_refresh_check_priority_and_expiry(tmp_path):
    b = EventBlocks(tmp_path / "e.db", transport=httpx.MockTransport(binance))
    assert b.refresh(now=NOW) == {"monitoring": 1, "new_listing": 1, "delisting": 2}
    assert b.check("zil", NOW)["kind"] == "monitoring" and b.check("ZIL", NOW)["exit"]
    assert b.check("NEWC", NOW)["exit"] is False
    assert b.check("DEAD", NOW)["kind"] == "delisting" and b.check("OLD", NOW) is None and b.check("ETH", NOW) is None
    # a tag that disappears lapses after 3 days; a delisting block lasts 45 days from the notice
    assert b.check("ZIL", NOW + 4 * 86400) is None
    assert b.check("DEAD", NOW + 30 * 86400) and b.check("DEAD", NOW + 41 * 86400) is None
    # manual blocks; the most serious kind wins; removal
    b.add("ZIL", "unlock", 30, "team unlock 2026-12-20", now=NOW)
    b.add("ZIL", "hack", 10, "bridge exploit", now=NOW)
    assert b.check("ZIL", NOW)["kind"] == "hack"
    assert b.remove("ZIL", "hack") == 1 and b.check("ZIL", NOW)["kind"] == "monitoring"
    assert b.check("ZIL", NOW + 10 * 86400)["kind"] == "unlock"


def test_refresh_failure_keeps_existing_blocks(tmp_path):
    b = EventBlocks(tmp_path / "e.db", transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    b.add("AAA", "manual", 5, now=NOW)
    assert b.refresh(now=NOW) == {"monitoring": 0, "new_listing": 0, "delisting": 0}
    assert b.check("AAA", NOW)


# ------------------------------------------------------------------ derivlog
def fapi(calls):
    def h(req: httpx.Request) -> httpx.Response:
        p, q = req.url.path, dict(req.url.params)
        calls.append((p, q))
        if p.endswith("/ticker/24hr"):
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "quoteVolume": "9e9"}, {"symbol": "ETHUSDT", "quoteVolume": "5e9"},
                                             {"symbol": "ZILUSDT", "quoteVolume": "1e6"}, {"symbol": "BTCUSDC", "quoteVolume": "8e9"}])
        if p.endswith("/premiumIndex"):
            return httpx.Response(200, json=[{"symbol": s, "markPrice": "101", "indexPrice": "100", "lastFundingRate": "0.0001"}
                                             for s in ("BTCUSDT", "ETHUSDT", "ZILUSDT", "XRPUSDT")])
        if "/futures/data/" in p:
            if "endTime" in q:
                return httpx.Response(200, json=[])
            ts = (NOW // 900 * 900 - 900) * 1000
            row = {"timestamp": ts, "sumOpenInterest": "10", "sumOpenInterestValue": "1000", "longShortRatio": "2.5",
                   "buySellRatio": "1.1"}
            return httpx.Response(200, json=[row])
        if "alternative.me" in req.url.host:
            return httpx.Response(200, json={"data": [{"value": "13", "timestamp": str(NOW)}]})
        if "deribit" in req.url.host:
            return httpx.Response(200, json={"result": {"data": [[NOW * 1000, 50, 52, 49, 51.5]]}})
        if "coinmetrics" in req.url.host:
            return httpx.Response(200, json={"data": [{"asset": "btc", "time": "2026-12-02T00:00:00Z", "CapMVRVCur": "1.12"}]})
        return httpx.Response(404)
    return h


def test_derivlog_records_and_tops_up(tmp_path):
    calls = []
    d = DerivLog(tmp_path / "d.db", max_symbols=2, transport=httpx.MockTransport(fapi(calls)), pause=0)
    assert d.step({"ZIL", "NOPE"}, now=NOW, wait=True)
    db = sqlite3.connect(tmp_path / "d.db")
    rows = {(r[0], r[1]): r[2:] for r in db.execute(
        "SELECT symbol, ts, funding, basis_pct, oi, oi_usd, ls_accounts, ls_top_positions, taker_buy_sell FROM deriv")}
    grid = NOW // 900 * 900
    # top 2 by volume plus the agent's own coin that has a perpetual; USDC pair and unknown coin ignored
    assert {s for s, _ in rows} == {"BTCUSDT", "ETHUSDT", "ZILUSDT"}
    assert rows[("ZILUSDT", grid)][:2] == (0.0001, 1.0)
    assert rows[("ZILUSDT", grid - 900)][2:] == (10.0, 1000.0, 2.5, 2.5, 1.1)
    assert dict(db.execute("SELECT metric, value FROM daily")) == {"fear_greed": 13.0, "dvol_btc": 51.5, "dvol_eth": 51.5, "mvrv_btc": 1.12}
    # first sight of a symbol asks for the full history (limit 500), later runs only top up
    first = [q for p, q in calls if p.endswith("openInterestHist") and q["symbol"] == "BTCUSDT"]
    assert first[0]["limit"] == "500" and len(first) == 1            # a short page ends the back-fill
    assert not d.step(now=NOW + 300, wait=True)                       # not due yet
    n = len(calls)
    assert d.step(now=NOW + 3700, wait=True)
    later = [q for p, q in calls[n:] if p.endswith("openInterestHist")]
    assert later and all(q["limit"] == "8" for q in later)
    assert not any("alternative.me" in json.dumps(q) for _, q in calls[n:]) and d.summary()["symbols"] == 3
