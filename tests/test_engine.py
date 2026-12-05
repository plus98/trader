"""End-to-end engine behaviour on a fake venue + paper fills + scripted Claude."""
import json

import pytest

from tradebot.config import Config, LearningCfg, ReviewCfg, RiskCfg, SignalsCfg, StrategyCfg
from tradebot.engine import Engine
from tradebot.learning import optimize, write_post_mortems
from tradebot.models import Action, Signal
from tradebot.signals import SignalService
from tradebot.signals.sources import FileSource

from conftest import FakeLLM, trend_candles


def make_engine(tmp_path, venue, llm, **over):
    cfg = Config(mode="paper", symbols=["BTCTMN"], timeframe="1h", lookback_bars=300,
                 data_dir=str(tmp_path), strategy=StrategyCfg("ema_cross", {"trend": 0}),
                 risk=RiskCfg(min_order_quote=0, max_spread_pct=5, max_order_quote=1e15),
                 review=ReviewCfg(enabled=True), learning=LearningCfg(enabled=False))
    for k, v in over.items():
        setattr(cfg, k, v)
    cfg.exchange.name = "fake"
    e = Engine(cfg, live=False)
    e.llm = llm
    e.cfg.execution.fill_timeout_seconds = 0
    return e


def force_signal(engine, action):
    class S:
        name, warmup = "forced", 10

        def evaluate(self, c):
            return Signal(action, "forced", f"forced {action.value}")

        def describe(self):
            return "forced()"

    engine._active_strategy = lambda symbol: S()


def _fix_clock(monkeypatch, venue):
    now = venue.c[-1].ts + 3600 + 5   # just after the last bar closed
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now)
    return now


def test_buy_approved_then_stop_exit(tmp_path, venue, monkeypatch):
    _fix_clock(monkeypatch, venue)
    llm = FakeLLM("approve", 0.9)
    e = make_engine(tmp_path, venue, llm)
    force_signal(e, Action.BUY)
    e.tick()
    pos = e.journal.positions()["BTCTMN"]
    assert pos.qty > 0 and pos.stop < pos.entry_price
    ctx = json.loads(e.journal.rows("SELECT context FROM decisions")[0]["context"])
    assert ctx["proposed_trade"]["stop"] == pytest.approx(pos.stop)
    assert "lessons" in ctx and "your_veto_calibration" in ctx
    # price collapses below the stop -> exit without asking Claude
    calls = len(llm.calls)
    venue.now_price = pos.stop * 0.95
    force_signal(e, Action.HOLD)
    e.tick()
    assert "BTCTMN" not in e.journal.positions()
    t = e.journal.rows("SELECT * FROM closed_trades")[0]
    assert t["exit_reason"] == "stop" and t["pnl"] < 0
    assert len(llm.calls) == calls
    # self-improvement: post-mortem writes a lesson from that trade
    assert write_post_mortems(e.journal, llm, 10) == 1
    assert e.journal.active_lessons()[0]["text"] == "keep following the plan"


def test_veto_blocks_entry(tmp_path, venue, monkeypatch):
    _fix_clock(monkeypatch, venue)
    e = make_engine(tmp_path, venue, FakeLLM("reject", 0.8))
    force_signal(e, Action.BUY)
    e.tick()
    assert not e.journal.positions()
    assert e.journal.rows("SELECT outcome FROM decisions")[0]["outcome"] == "vetoed"


def test_low_confidence_approval_is_a_veto(tmp_path, venue, monkeypatch):
    _fix_clock(monkeypatch, venue)
    e = make_engine(tmp_path, venue, FakeLLM("approve", 0.3))
    force_signal(e, Action.BUY)
    e.tick()
    assert not e.journal.positions()


def test_kill_switch_and_stale_data_block(tmp_path, venue, monkeypatch):
    now = _fix_clock(monkeypatch, venue)
    e = make_engine(tmp_path, venue, FakeLLM())
    force_signal(e, Action.BUY)
    e.kill_file.write_text("1")
    e.tick()
    assert e.journal.rows("SELECT detail FROM decisions")[0]["detail"] == "kill switch is on"
    e.kill_file.unlink()
    # a fresh engine whose newest bar is 10h old (feed stopped) must not enter
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now + 3600 * 10)
    e2 = make_engine(tmp_path / "fresh", venue, FakeLLM())
    force_signal(e2, Action.BUY)
    e2.tick()
    assert not e2.journal.positions() and not e2.journal.rows("SELECT * FROM fills")
    details = [r["detail"] for r in e2.journal.rows("SELECT detail FROM decisions")]
    assert details in ([], ["market data is stale"])      # first sight waits for the next bar
    assert any("stale" in ev["message"] for ev in e2.journal.rows("SELECT message FROM events"))


def test_evaluates_entries_once_per_closed_bar(tmp_path, venue, monkeypatch):
    _fix_clock(monkeypatch, venue)
    llm = FakeLLM("reject")
    e = make_engine(tmp_path, venue, llm)
    force_signal(e, Action.BUY)
    e.tick()
    e.tick()
    assert len(e.journal.rows("SELECT * FROM decisions")) == 1


def test_channel_signals_ingested_and_scored(tmp_path, venue):
    inbox = tmp_path / "inbox.jsonl"
    inbox.write_text(json.dumps({"channel": "@chan", "id": "1", "ts": venue.c[100].ts,
                                 "text": "خرید بیت کوین"}, ensure_ascii=False) + "\n")
    from tradebot.journal import Journal
    j = Journal(tmp_path / "j.db")
    svc = SignalService(j, [FileSource(str(inbox), tmp_path)], FakeLLM(), venue, "TMN")
    assert svc.poll() == 1 and svc.poll() == 0           # de-duplicated
    j.x("UPDATE channel_signals SET price_at_signal=?", (venue.c[100].close,))
    assert svc.evaluate(now=venue.c[-1].ts) == 1
    rel = svc.reliability()["@chan"]
    assert rel["scored"] == 1 and 0.4 < rel["reliability"] < 0.7   # prior keeps one call from dominating


def test_walk_forward_optimizer_is_guarded(tmp_path, venue):
    venue.c = trend_candles(24 * 50, drift=0.0015, amp=0.02)
    from tradebot.journal import Journal
    j = Journal(tmp_path / "j.db")
    cfg = Config(symbols=["BTCTMN"], timeframe="1h", lookback_bars=250, data_dir=str(tmp_path),
                 learning=LearningCfg(train_days=30, test_days=12),
                 risk=RiskCfg(min_order_quote=0, max_order_quote=1e15))
    res = optimize(venue, j, cfg, "BTCTMN", now=venue.c[-1].ts + 3601)
    assert res["leaderboard"] and any(r["current"] for r in res["leaderboard"])
    row = j.rows("SELECT * FROM optimizations")
    if res["adopted"]:
        assert j.active_params("BTCTMN")["strategy"] == row[0]["strategy"]
    else:
        assert j.active_params("BTCTMN") is None
    assert j.get("leaderboard:BTCTMN")["rows"]


def test_candles_are_cached_until_next_bar_closes(tmp_path, venue, monkeypatch):
    now = _fix_clock(monkeypatch, venue)
    e = make_engine(tmp_path, venue, FakeLLM())
    calls = []
    orig = venue.candles
    venue.candles = lambda *a, **k: calls.append(1) or orig(*a, **k)
    e._closed_candles("BTCTMN", now)
    e._closed_candles("BTCTMN", now + 60)            # same bar: served from cache
    assert len(calls) == 1
    e._closed_candles("BTCTMN", now + 3600 + 30)     # a new 1h bar has closed: refetch
    assert len(calls) == 2


def test_max_open_positions_blocks_new_entries(tmp_path, venue, monkeypatch):
    from tradebot.models import Position
    _fix_clock(monkeypatch, venue)
    e = make_engine(tmp_path, venue, FakeLLM())
    e.cfg.risk.max_open_positions = 1
    e.cfg.portfolio.rotation = False
    e.journal.save_position(Position("OTHERTMN", 1, 1, 0.5, None, 1, 0, "x"))
    force_signal(e, Action.BUY)
    e.tick()
    assert "positions already open" in e.journal.rows("SELECT detail FROM decisions")[0]["detail"]


# ------------------------------------------------------------- event blocks
def _events_engine(tmp_path, venue, enforce):
    from tradebot.config import EventsCfg
    e = make_engine(tmp_path, venue, FakeLLM("approve", 0.9),
                    events=EventsCfg(enabled=True, enforce=enforce, path=str(tmp_path / "events.db")))
    e.blocks.refresh = lambda *a, **k: {}            # no network in tests
    return e


def test_event_block_log_only_does_not_change_trading(tmp_path, venue, monkeypatch):
    _fix_clock(monkeypatch, venue)
    e = _events_engine(tmp_path, venue, enforce=False)
    e.blocks.add("BTC", "monitoring", 3, "Binance monitoring tag")
    force_signal(e, Action.BUY)
    e.tick()
    assert "BTCTMN" in e.journal.positions()
    assert any("would be blocked" in x["message"] for x in e.journal.rows("SELECT * FROM events WHERE kind='events'"))


def test_event_block_enforced_blocks_entry_and_closes_position(tmp_path, venue, monkeypatch):
    now = _fix_clock(monkeypatch, venue)
    e = _events_engine(tmp_path, venue, enforce=True)
    e.blocks.add("BTC", "unlock", 30, "team unlock")
    force_signal(e, Action.BUY)
    e.tick()
    d = e.journal.rows("SELECT * FROM decisions")
    assert not e.journal.positions() and d[0]["outcome"] == "blocked" and "unlock" in d[0]["detail"]
    # an unlock block never closes a position; a delisting block does (on the next closed bar)
    e.blocks.remove("BTC")
    venue.c.append(type(venue.c[-1])(venue.c[-1].ts + 3600, *[venue.c[-1].close] * 4, 1.0))
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now + 3600)
    e.tick()
    assert "BTCTMN" in e.journal.positions()
    force_signal(e, Action.HOLD)
    e.blocks.add("BTC", "unlock", 30, "team unlock")
    venue.c.append(type(venue.c[-1])(venue.c[-1].ts + 3600, *[venue.c[-1].close] * 4, 1.0))
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now + 7200)
    e.tick()
    assert "BTCTMN" in e.journal.positions()
    e.blocks.add("BTC", "delisting", 30, "Binance Will Delist BTC")
    venue.c.append(type(venue.c[-1])(venue.c[-1].ts + 3600, *[venue.c[-1].close] * 4, 1.0))
    monkeypatch.setattr("tradebot.engine.time.time", lambda: now + 10800)
    e.tick()
    assert not e.journal.positions()
    assert e.journal.rows("SELECT exit_reason FROM closed_trades")[0]["exit_reason"] == "event: delisting"


class _FlakyStatus:
    """An exchange that fills the order but cannot be asked about it (Nobitex, 2026-12-04)."""

    def __init__(self, fail_times, filled=0.5, wallet=True):
        self.fail_times, self.filled, self.wallet = fail_times, filled, wallet
        self.calls = self.cancels = 0
        self.held = 1.0

    def balances(self):
        from tradebot.exchange import ExchangeError
        from tradebot.models import Balance
        if not self.wallet:
            raise ExchangeError("balances down")
        return {"BTC": Balance("BTC", self.held)}

    def place_limit_order(self, symbol, side, qty, price, cid):
        from tradebot.models import Order
        self.held += self.filled                      # the order fills at once on the exchange...
        self.order = Order(cid, symbol, side, "LIMIT", price, qty)
        return self.order                             # ...but the reply still says "active"

    def get_order(self, cid):
        import dataclasses
        from tradebot.exchange import ExchangeError
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ExchangeError("No Order matches the given query.", 404)
        return dataclasses.replace(self.order, executed_qty=self.filled, executed_quote=self.filled * 100.0,
                                   active=False, status="DONE")

    def cancel_order(self, cid):
        self.cancels += 1


def _exec(tmp_path, venue, monkeypatch, ex):
    from tradebot.models import Side
    e = make_engine(tmp_path, venue, FakeLLM([]))
    e.ex, e.live = ex, True
    e.cfg.execution.fill_timeout_seconds = 5
    clock = [1_000_000.0]
    monkeypatch.setattr("tradebot.engine.time.time", lambda: clock[0])
    monkeypatch.setattr("tradebot.engine.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    return e, lambda: e._execute("BTCTMN", Side.BUY, 0.5, venue.orderbook("BTCTMN"))


def test_failed_status_lookup_does_not_lose_a_filled_order(tmp_path, venue, monkeypatch):
    # one failed lookup, then the exchange answers: the fill is reported normally
    ex = _FlakyStatus(fail_times=1)
    _, run = _exec(tmp_path, venue, monkeypatch, ex)
    order = run()
    assert order.executed_qty == 0.5 and order.status == "DONE" and ex.cancels == 0


def test_fill_is_read_from_the_wallet_when_status_never_answers(tmp_path, venue, monkeypatch):
    ex = _FlakyStatus(fail_times=10**6, filled=0.4)           # partial fill, status never readable
    e, run = _exec(tmp_path, venue, monkeypatch, ex)
    order = run()
    assert abs(order.executed_qty - 0.4) < 1e-12 and not order.active and order.status == "FROM_WALLET"
    assert abs(order.avg_price - venue.orderbook("BTCTMN").best_ask) < 1e-6 and ex.cancels == 1
    assert any("read from the wallet" in r["message"] for r in e.journal.rows("SELECT message FROM events"))
    # nothing moved in the wallet: reported as not filled, not as an error
    ex2 = _FlakyStatus(fail_times=10**6, filled=0.0)
    _, run2 = _exec(tmp_path / "b", venue, monkeypatch, ex2)
    assert run2().executed_qty == 0.0


def test_unknown_order_result_is_a_loud_error(tmp_path, venue, monkeypatch):
    from tradebot.exchange import ExchangeError
    ex = _FlakyStatus(fail_times=10**6, wallet=False)
    e, run = _exec(tmp_path, venue, monkeypatch, ex)
    with pytest.raises(ExchangeError, match="result unknown"):
        run()
    assert any(r["level"] == "error" and "untracked" in r["message"]
               for r in e.journal.rows("SELECT level, message FROM events"))
