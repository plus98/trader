"""The lead-lag recorder's rule, replayed on synthetic feeds (no network)."""
import json
import sqlite3

from tradebot.leadlag import EXIT_S, LeadLag, Market, binance_base, scoreboard, top_of_book

T0 = 1_796_400_000.0
M = [Market("AAAUSDT", "AAA", "USDT", "public:orderbook-AAAUSDT"), Market("AAATMN", "AAA", "TMN", "public:orderbook-AAAIRT"),
     Market("BBBUSDT", "BBB", "USDT", "public:orderbook-BBBUSDT")]


def feed(core, t, aaa, bbb=50.0, usdt=(99.9, 100.1), tmn=None, depth=500.0, usdt_tmn=300_000.0):
    core.on_binance("AAA", aaa, t)
    core.on_binance("BBB", bbb, t)
    core.on_book("USDTTMN", usdt_tmn, usdt_tmn, 1e9, t)
    core.on_book("AAAUSDT", usdt[0], usdt[1], depth, t)
    core.on_book("BBBUSDT", 49.9, 50.1, depth, t)
    b, a = tmn or (usdt[0] * usdt_tmn, usdt[1] * usdt_tmn)
    core.on_book("AAATMN", b, a, depth * usdt_tmn, t)
    core.tick(t)


def rows(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id")]


def test_helpers():
    assert binance_base("1M_PEPE") == "PEPE" and binance_base("1K_SHIB") == "SHIB" and binance_base("zec") == "ZEC"
    assert top_of_book([["99", "1"], ["98", "5"]], [["101.05", "2"], ["101", "1"], ["103", "9"]]) == (99.0, 101.0, 101.0 + 2 * 101.05)
    assert top_of_book([], [["1", "1"]]) is None and top_of_book([["200", "1"]], [["100", "1"]]) is None


def test_jump_opens_paper_trades_and_scores_them(tmp_path):
    db = tmp_path / "l.db"
    core = LeadLag(db, M)
    for i in range(60):                                    # a quiet minute
        feed(core, T0 + i, 100.0)
    assert not core.open
    # Binance jumps 1.5% in three seconds; the USDT book does not move, the Toman book follows at once
    for i, px in enumerate((100.5, 101.0, 101.5)):
        feed(core, T0 + 60 + i, px, tmn=(99.9 * 300_000 * px / 100, 100.1 * 300_000 * px / 100))
    assert set(core.open) == {"AAAUSDT", "AAATMN"}        # BBB did not jump
    t_trig = T0 + 61                                       # +1.0% reached on the second jump tick
    r = {x["symbol"]: x for x in rows(db)}
    assert r["AAAUSDT"]["ts"] == t_trig and abs(r["AAAUSDT"]["bn_jump_pct"] - 1.0) < 1e-6
    assert abs(r["AAAUSDT"]["loc_ret_pct"]) < 1e-9 and abs(r["AAATMN"]["loc_ret_pct"] - 1.0) < 1e-6
    assert abs(r["AAATMN"]["depth_usd"] - 500) < 1e-6 and r["AAAUSDT"]["fee"] == 0.0013 and r["AAATMN"]["fee"] == 0.0025
    # two seconds later the USDT ask has started to follow: that is the paper entry price
    feed(core, T0 + 63, 101.5, usdt=(100.2, 100.4))
    assert {x["symbol"]: x["entry_ask"] for x in rows(db)}["AAAUSDT"] == 100.4
    # no second trade in the same market while the first is running, even if Binance keeps rising
    for i in range(64, 64 + 200):
        feed(core, T0 + i, 101.5 + (i - 64) * 0.02, usdt=(101.2, 101.4))
    assert len(rows(db)) == 2
    for i in range(264, 61 + EXIT_S + 2):
        feed(core, T0 + i, 105.0, usdt=(101.2, 101.4))
    x = {y["symbol"]: y for y in rows(db)}["AAAUSDT"]
    assert x["bid_1m"] == 101.2 and x["bid_15m"] == 101.2 and x["bn_15m"] == 105.0 and x["done"] == 0
    path = json.loads(x["path"])
    assert path[0][0] < 0 and any(p[0] == 0 or p[0] == 1 for p in path)          # history before and after the trigger

    s = scoreboard(db, now=T0 + 61 + EXIT_S + 5)
    # only the lagging USDT market counts for the gate; the Toman market had already followed
    assert s["closed"] == 1 and s["all_triggers"] == 2 and s["open"] == 0 and not s["passed"]
    expect = (101.2 * (1 - 0.0013) / (100.4 * (1 + 0.0013)) - 1) * 100
    assert abs(s["avg_pct"] - round(expect, 3)) < 1e-9 and s["recent"][0]["symbol"] == "AAAUSDT"
    assert s["already_followed_avg_pct"] is not None and s["by_exit_pct"]["1m"] == s["avg_pct"]
    assert abs(s["entry_delay_cost_pct"] - round((100.4 / 100.1 - 1) * 100, 3)) < 1e-9


def test_wide_spread_or_thin_book_is_recorded_but_not_counted(tmp_path):
    db = tmp_path / "l.db"
    core = LeadLag(db, M[:1])
    for i in range(60):
        feed(core, T0 + i, 100.0, usdt=(99.0, 101.0))      # 2% spread
    feed(core, T0 + 60, 102.0, usdt=(99.0, 101.0))
    for i in range(61, 61 + EXIT_S + 2):
        feed(core, T0 + i, 102.0, usdt=(101.0, 103.0))
    s = scoreboard(db, now=T0 + 2000)
    assert s["all_triggers"] == 1 and s["untradable"] == 1 and s["closed"] == 0


def test_no_trigger_while_a_feed_is_down_and_restart_discards_open_trades(tmp_path):
    db = tmp_path / "l.db"
    core = LeadLag(db, M[:1])
    for i in range(60):
        feed(core, T0 + i, 100.0)
    # Nobitex goes silent for 30 s while Binance jumps: stale book, so no paper trade
    for i in range(60, 90):
        core.on_binance("AAA", 100.0 if i < 70 else 103.0, T0 + i)     # jump once the book is >8 s old
        core.tick(T0 + i)
    assert not rows(db)
    feed(core, T0 + 90, 103.0)                             # feed back; jump is still inside the 60 s window
    assert len(rows(db)) == 1
    core2 = LeadLag(db, M[:1])                              # restart: the half-finished trade cannot be scored
    assert rows(db)[0]["done"] == 2 and scoreboard(db, now=T0 + 100)["all_triggers"] == 0 and not core2.open
