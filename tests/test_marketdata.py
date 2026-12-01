"""nerkh.io integration: parsing, hard daily quota, dashboard dollar conversion."""
import httpx
import pytest

from tradebot.dashboard.server import account_view
from tradebot.journal import Journal
from tradebot.marketdata import NerkhClient, flatten_prices

V2 = {"data": {"message": "Success", "status": 200, "timestamp": 1745786995, "prices": {
    "USD": {"min": {"1hour": "83133"}, "max": {"1hour": "83233"}, "current": "83233",
            "ch_24h_percent": 0.45, "update": "1404-02-08 00:18:32"},
    "gold": {"GOLD18K": {"current": "6,500,000", "ch_24h_percent": -0.2, "update": "x"}}}}}


def test_flatten_finds_nested_prices():
    p = flatten_prices(V2)
    assert p["USD"]["price"] == 83233 and p["USD"]["change_24h_pct"] == 0.45
    assert p["GOLD18K"]["price"] == 6_500_000 and p["GOLD18K"]["group"] == "gold"


def client(tmp_path, handler, max_calls=6):
    store = Journal(tmp_path / "shared.db")
    return NerkhClient(store, token="t", max_calls_per_day=max_calls,
                       transport=httpx.MockTransport(handler)), store


def test_quota_is_hard_and_counts_failures(tmp_path):
    seen = []

    def h(req):
        seen.append(req)
        assert req.headers["Authorization"] == "Bearer t"
        return httpx.Response(500 if len(seen) == 1 else 200, json=V2)

    nk, store = client(tmp_path, h, max_calls=3)
    now = 1_800_000_000
    assert nk.refresh(now) is None                  # failed call still counts
    assert nk.refresh(now + 1)["USD"]["price"] == 83233
    assert nk.refresh(now + 2) is not None
    assert nk.refresh(now + 3) is None              # 4th call in 24h refused locally
    assert len(seen) == 3
    assert nk.calls_last_24h(now + 3) == 3
    assert nk.refresh(now + 86400 + 5) is not None  # window rolls
    assert store.get("nerkh_latest")["prices"]["USD"]["price"] == 83233


def test_due_spreads_calls_over_the_day(tmp_path):
    nk, _ = client(tmp_path, lambda r: httpx.Response(200, json=V2), max_calls=6)
    now = 1_800_000_000
    assert nk.due(now)
    nk.refresh(now)
    assert not nk.due(now + 3600)                  # 4 h spacing for 6/day
    assert nk.due(now + 4 * 3600 + 1)


def test_quota_exceeded_pauses_24h(tmp_path):
    calls = []
    nk, store = client(tmp_path, lambda r: calls.append(1) or httpx.Response(460, json={"error": "QuotaExceeded"}))
    now = 1_800_000_000
    assert nk.refresh(now) is None
    assert nk.refresh(now + 10) is None and len(calls) == 1
    assert not nk.due(now + 5 * 3600)


def test_no_token_never_calls(tmp_path, monkeypatch):
    monkeypatch.delenv("NERKH_API_TOKEN", raising=False)
    store = Journal(tmp_path / "s.db")
    nk = NerkhClient(store, transport=httpx.MockTransport(lambda r: pytest.fail("called")))
    assert not nk.enabled and nk.refresh() is None and not nk.due()


def test_account_view_uses_usdt_until_nerkh_then_free_market(tmp_path):
    j, shared = Journal(tmp_path / "j.db"), Journal(tmp_path / "shared.db")
    for ts, acc, usdt in [(100, 3_000_000, 300_000), (200, 3_000_000, 300_000), (300, 3_000_000, 300_000)]:
        j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn) VALUES(?,?,?,?,?)", (ts, acc, 0, acc, usdt))
    shared.x("INSERT INTO fx_rates(ts, source, symbol, price) VALUES(250, 'nerkh', 'USD', 200000)")
    v = account_view(j, shared)
    assert [p[2] for p in v["points"]] == [10, 10, 15]     # 3M/300k, 3M/300k, then 3M/200k
    assert "then free-market" in v["usd_source"]


def test_dashboard_json_never_contains_infinity_or_nan():
    import json
    from tradebot.dashboard.server import to_json
    body = to_json({"pf": float("inf"), "x": [float("nan"), 1.5], "n": {"y": float("-inf")}})
    assert json.loads(body) == {"pf": None, "x": [None, 1.5], "n": {"y": None}}
    assert b"Infinity" not in body and b"NaN" not in body


def test_account_view_continuous_across_currency_switch_with_benchmarks(tmp_path):
    j = Journal(tmp_path / "j.db")
    # before the switch: Toman rows (unit NULL); after: USDT rows
    j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn) VALUES(100, 0, 0, 3000000, 300000)")
    j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn, unit, btc_usdt) VALUES(200, 0, 0, 10, 300000, 'USDT', 60000)")
    j.x("INSERT INTO equity(ts, equity, quote, account, usdt_tmn, unit, btc_usdt) VALUES(300, 0, 0, 11, 300000, 'USDT', 66000)")
    j.set("bench_start", {"ts": 200, "equity_usdt": 10, "btc_usdt": 60000})
    v = account_view(j, None)
    assert [p[1] for p in v["points"]] == [3_000_000, 3_000_000, 3_300_000]    # Toman, continuous
    assert [round(p[2], 6) for p in v["points"]] == [10, 10, 11]              # dollars
    assert v["benchmarks"]["hold_usdt"] == [[200, 10], [300, 10]]
    assert [round(x[1], 6) for x in v["benchmarks"]["hold_btc"]] == [10, 11]  # BTC +10%


def test_context_feeds_fail_open(tmp_path):
    from tradebot.marketdata import ContextFeeds

    def h(req):
        if "alternative.me" in str(req.url):
            return httpx.Response(200, json={"data": [{"value": "12", "value_classification": "Extreme Fear"}]})
        return httpx.Response(503, json={})
    store = Journal(tmp_path / "s.db")
    items = ContextFeeds(store, None, transport=httpx.MockTransport(h)).refresh()
    assert items == {"fear_greed": {"value": 12, "label": "Extreme Fear"}}
    assert ContextFeeds(store).latest() == items
