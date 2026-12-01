"""Self-improvement. Four feedback loops, all bounded by guardrails:

1. Walk-forward champion/challenger optimisation (``optimize``)
   Every strategy x parameter set is fitted on a TRAIN window, the best few are re-tested on an
   unseen TEST window, and a challenger replaces the current setup only if it beats it out of
   sample by ``min_improvement`` with enough trades and a positive return.
2. Post-mortem lessons (``write_post_mortems``)
   After each closed trade Claude writes one specific, testable lesson. Lessons are bounded in
   number and fed into future reviews.
3. Veto calibration (``score_counterfactuals``)
   For every trade Claude rejected, we simulate what would have happened. The reviewer is told
   whether its vetoes have been saving or costing money.
4. Channel reliability (signals.SignalService.evaluate / reliability)
   Every channel call is scored against real prices; trust is earned with a track record.

What self-improvement may NOT change: risk limits, position caps, live/paper mode.
"""
from __future__ import annotations

import itertools
import json
import logging
import random
import time

from .backtest import run_backtest
from .config import Config
from .exchange.base import TIMEFRAMES, Exchange, closed_only
from .journal import Journal
from .llm import LLMError, MeteredLLM, post_mortem
from .strategies import REGISTRY, build

log = logging.getLogger(__name__)

MAX_COMBOS_PER_STRATEGY = 24
FINALISTS = 6


def _grid(cls) -> list[dict]:
    space = cls.param_space
    if not space:
        return [{}]
    keys = list(space)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*(space[k] for k in keys))]
    # drop obviously invalid ones (fast >= slow etc.)
    combos = [c for c in combos if not ("fast" in c and "slow" in c and c["fast"] >= c["slow"])]
    if len(combos) > MAX_COMBOS_PER_STRATEGY:
        combos = random.Random(42).sample(combos, MAX_COMBOS_PER_STRATEGY)
    return combos


def current_setup(cfg: Config, journal: Journal, symbol: str) -> tuple[str, dict]:
    a = journal.active_params(symbol)
    if a:
        return a["strategy"], a["params"]
    return cfg.strategy.name, cfg.strategy.params


def optimize(ex: Exchange, journal: Journal, cfg: Config, symbol: str,
             now: float | None = None) -> dict:
    now = now or time.time()
    L = cfg.learning
    tf_sec = TIMEFRAMES[cfg.timeframe]
    warm = cfg.lookback_bars * tf_sec
    start = int(now - (L.train_days + L.test_days) * 86400 - warm)
    candles = closed_only(ex.candles(symbol, cfg.timeframe, start, int(now)), cfg.timeframe, now)
    test_start_ts = now - L.test_days * 86400
    test_idx = next((i for i, c in enumerate(candles) if c.ts >= test_start_ts), len(candles))
    if test_idx < cfg.lookback_bars // 2 or len(candles) - test_idx < 24:
        msg = f"not enough history for {symbol} ({len(candles)} bars)"
        journal.event("learning", msg, "warning")
        return {"adopted": False, "reason": msg}
    train = candles[:test_idx]
    m = ex.market(symbol)
    kw = dict(timeframe=cfg.timeframe, starting_equity=cfg.paper_starting_quote,
              lookback=cfg.lookback_bars, amount_precision=m.amount_precision)

    # ---- stage 1: fit on train
    fitted = []
    for name, cls in REGISTRY.items():
        for params in _grid(cls):
            try:
                strat = build(name, params)
            except ValueError:
                continue
            if strat.warmup >= len(train) - 24:
                continue
            res = run_backtest(train, strat, cfg.risk, **kw)
            fitted.append((res.score, name, params, res))
    fitted.sort(key=lambda t: t[0], reverse=True)
    # keep the best few, max 2 per strategy family for diversity
    finalists, per_family = [], {}
    for f in fitted:
        if f[0] <= 0 or per_family.get(f[1], 0) >= 2:
            continue
        per_family[f[1]] = per_family.get(f[1], 0) + 1
        finalists.append(f)
        if len(finalists) >= FINALISTS:
            break

    # ---- stage 2: out-of-sample test
    cur_name, cur_params = current_setup(cfg, journal, symbol)
    cur_test = run_backtest(candles, build(cur_name, cur_params), cfg.risk, start_index=test_idx, **kw)
    board = [{"strategy": cur_name, "params": cur_params, "train_score": None,
              "test": cur_test.summary(), "current": True}]
    best = None
    for train_score, name, params, _ in finalists:
        t = run_backtest(candles, build(name, params), cfg.risk, start_index=test_idx, **kw)
        board.append({"strategy": name, "params": params, "train_score": train_score,
                      "wf_efficiency": round(t.score / train_score, 3) if train_score else None,
                      "test": t.summary(), "current": False})
        if best is None or t.score > best[2].score:
            best = (name, params, t, train_score)

    adopted, reason = False, "no challenger passed training"
    if best:
        name, params, t, _ = best
        same = name == cur_name and params == cur_params
        wfe = (t.score / best[3]) if best[3] else 0.0
        if same:
            reason = "current setup is still the best"
        elif wfe < L.min_wf_efficiency:
            reason = (f"best challenger looks overfit (walk-forward efficiency {wfe:.2f} < "
                      f"{L.min_wf_efficiency})")
        elif t.trades < L.min_test_trades:
            reason = f"best challenger made only {t.trades} test trades"
        elif t.total_return_pct <= 0:
            reason = "best challenger lost money out of sample"
        elif t.score < cur_test.score + L.min_improvement:
            reason = f"challenger {t.score:.2f} does not beat current {cur_test.score:.2f} by {L.min_improvement}"
        else:
            adopted = cfg.learning.auto_adopt
            reason = (f"{name} beat current out of sample ({t.score:.2f} vs {cur_test.score:.2f})"
                      + ("" if adopted else " - leaderboard only (learning.auto_adopt is off)"))
            if adopted:
                journal.set_active_params(symbol, name, params)
        journal.x("""INSERT INTO optimizations(ts,symbol,strategy,old_params,new_params,old_score,new_score,
                     adopted,detail) VALUES(?,?,?,?,?,?,?,?,?)""",
                  (int(now), symbol, name, json.dumps({"strategy": cur_name, "params": cur_params}),
                   json.dumps(params), cur_test.score, t.score, int(adopted), reason))
    board.sort(key=lambda b: b["test"]["score"], reverse=True)
    journal.set(f"leaderboard:{symbol}", {"ts": int(now), "train_days": L.train_days,
                                          "test_days": L.test_days, "rows": board})
    journal.set(f"last_optimize:{symbol}", int(now))
    journal.event("learning", f"{symbol}: {reason}", "info")
    return {"adopted": adopted, "reason": reason, "leaderboard": board}


# ------------------------------------------------------------ post-mortems
def write_post_mortems(journal: Journal, llm: MeteredLLM | None, max_lessons: int) -> int:
    if not llm:
        return 0
    n = 0
    for t in journal.rows("SELECT * FROM closed_trades WHERE lesson_done=0 ORDER BY id LIMIT 5"):
        ctx = None
        if t["context_id"]:
            d = journal.rows("SELECT context, review FROM decisions WHERE id=?", (t["context_id"],))
            if d:
                ctx = {"context": json.loads(d[0]["context"] or "null"),
                       "review": json.loads(d[0]["review"] or "null")}
        existing = [l["text"] for l in journal.active_lessons(max_lessons)]
        try:
            out = post_mortem(llm, {k: t[k] for k in ("symbol", "strategy", "entry", "exit", "pnl",
                                                         "r_multiple", "exit_reason", "opened_at",
                                                         "closed_at")}, ctx, existing)
        except LLMError as e:
            journal.event("learning", f"post-mortem failed: {e}", "warning")
            break
        journal.add_lesson(t["id"], out["lesson"], out.get("tags", []), max_lessons)
        journal.x("UPDATE closed_trades SET lesson_done=1 WHERE id=?", (t["id"],))
        n += 1
    return n


# ------------------------------------------------------ veto calibration
def score_counterfactuals(ex: Exchange, journal: Journal, cfg: Config, horizon_bars: int = 72,
                          now: float | None = None) -> int:
    """Simulate vetoed entries with their planned stop / take-profit."""
    now = now or time.time()
    tf = TIMEFRAMES[cfg.timeframe]
    n = 0
    for d in journal.rows("""SELECT * FROM decisions WHERE outcome IN ('vetoed','not_selected') AND cf_done=0
                             AND ts < ?""", (int(now - horizon_bars * tf),)):
        ctx = json.loads(d["context"] or "{}")
        plan = ctx.get("proposed_trade", {})
        entry, stop, tp = plan.get("entry_price"), plan.get("stop"), plan.get("take_profit")
        if not entry or not stop:
            journal.x("UPDATE decisions SET cf_done=1 WHERE id=?", (d["id"],))
            continue
        try:
            bars = ex.candles(d["symbol"], cfg.timeframe, d["ts"], d["ts"] + horizon_bars * tf)
        except Exception as e:
            log.warning("counterfactual fetch failed: %s", e)
            continue
        r, how = simulate_r(bars, entry, stop, tp)
        journal.x("UPDATE decisions SET cf_done=1, cf_r=?, cf_exit=? WHERE id=?", (r, how, d["id"]))
        n += 1
    return n


def simulate_r(bars, entry: float, stop: float, tp: float | None) -> tuple[float, str]:
    risk = entry - stop
    if risk <= 0 or not bars:
        return 0.0, "invalid"
    for b in bars:
        if b.low <= stop:
            return -1.0, "stop"
        if tp and b.high >= tp:
            return round((tp - entry) / risk, 3), "take_profit"
    return round((bars[-1].close - entry) / risk, 3), "horizon"


def calibration(journal: Journal) -> dict:
    v = journal.rows("SELECT COUNT(*) n, AVG(cf_r) avg_r, SUM(cf_r>0) would_win FROM decisions "
                     "WHERE outcome='vetoed' AND cf_done=1 AND cf_r IS NOT NULL")[0]
    a = journal.rows("SELECT COUNT(*) n, AVG(r_multiple) avg_r, SUM(pnl>0) wins FROM closed_trades "
                     "WHERE strategy != 'core_trend'")[0]
    ns = journal.rows("SELECT COUNT(*) n, AVG(cf_r) avg_r FROM decisions "
                      "WHERE outcome='not_selected' AND cf_done=1 AND cf_r IS NOT NULL")[0]
    return {
        "not_selected_scored": ns["n"], "not_selected_avg_R_if_taken": round(ns["avg_r"] or 0, 3),
        "vetoed_scored": v["n"], "vetoed_avg_R_if_taken": round(v["avg_r"] or 0, 3),
        "vetoed_that_would_have_won": v["would_win"] or 0,
        "approved_closed": a["n"], "approved_avg_R": round(a["avg_r"] or 0, 3),
        "approved_wins": a["wins"] or 0,
        "interpretation": "vetoes are helping" if (v["n"] or 0) >= 5 and (v["avg_r"] or 0) < 0
        else "vetoes are costing money - be less strict" if (v["n"] or 0) >= 5 and (v["avg_r"] or 0) > 0.2
        else "not enough data yet",
    }
