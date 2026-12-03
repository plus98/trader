"""Command-line interface: `tradebot <command>`. Run `tradebot -h` for the list."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import indicators as ind
from . import learning
from .backtest import run_backtest
from .config import Config, load_config
from .exchange import TIMEFRAMES, create_exchange
from .exchange.base import closed_only
from .journal import Journal
from .strategies import REGISTRY, build


def _cfg(a) -> Config:
    cfg = load_config(a.config)
    if getattr(a, "mode", None):
        cfg.mode = a.mode
    return cfg


def _public(cfg: Config):
    return create_exchange(cfg.exchange.name, base_url=cfg.exchange.base_url, timeout=cfg.exchange.timeout)


def _candles(ex, symbol, timeframe, days, now=None):
    now = now or time.time()
    return closed_only(ex.candles(symbol, timeframe, int(now - days * 86400), int(now)), timeframe, now)


def _out(obj, as_json: bool):
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))
        return True
    return False


# ------------------------------------------------------------------ commands
def cmd_markets(a):
    cfg = _cfg(a)
    ms = [m for m in _public(cfg).markets().values() if not a.quote or m.quote == a.quote.upper()]
    ms.sort(key=lambda m: m.quote_volume_24h, reverse=True)
    rows = [{"symbol": m.symbol, "price": m.last_price, "change_24h_pct": m.change_24h,
             "quote_volume_24h": round(m.quote_volume_24h), "market_orders": m.market_orders_allowed}
            for m in ms[: a.top]]
    if _out(rows, a.json):
        return
    print(f"{'symbol':<12}{'price':>18}{'24h %':>9}{'24h volume':>22}")
    for r in rows:
        print(f"{r['symbol']:<12}{r['price']:>18,.8g}{r['change_24h_pct']:>9.2f}{r['quote_volume_24h']:>22,}")


def cmd_analyze(a):
    cfg = _cfg(a)
    ex = _public(cfg)
    tf = a.timeframe or cfg.timeframe
    c = _candles(ex, a.symbol, tf, cfg.lookback_bars * TIMEFRAMES[tf] / 86400 + 1)
    book = ex.orderbook(a.symbol)
    m = ex.market(a.symbol)
    sigs = {}
    for name in REGISTRY:
        s = build(name)
        sigs[name] = ({"action": "WARMUP", "reason": f"needs {s.warmup} bars"} if len(c) < s.warmup else
                      (lambda g: {"action": g.action.value, "reason": g.reason})(s.evaluate(c)))
    out = {"symbol": a.symbol, "timeframe": tf, "bars": len(c), "last_bar_utc": c[-1].ts if c else None,
           "price": book.mid, "spread_pct": round(book.spread_pct or 0, 3),
           "change_24h_pct": m.change_24h, "quote_volume_24h": m.quote_volume_24h,
           "indicators": ind.snapshot(c) if len(c) > 30 else {}, "strategy_signals": sigs}
    if _out(out, a.json):
        return
    print(f"{a.symbol} {tf}  price {book.mid:,.8g}  spread {out['spread_pct']}%  24h {m.change_24h:+.2f}%")
    for k, v in out["indicators"].items():
        print(f"  {k:<20}{v}")
    print("signals on the last closed bar:")
    for k, v in sigs.items():
        print(f"  {k:<22}{v['action']:<8}{v['reason']}")


def cmd_backtest(a):
    cfg = _cfg(a)
    ex = _public(cfg)
    tf = a.timeframe or cfg.timeframe
    c = _candles(ex, a.symbol, tf, a.days)
    m = ex.market(a.symbol)
    names = list(REGISTRY) if a.strategy == "all" else [a.strategy or cfg.strategy.name]
    params = json.loads(a.params) if a.params else None
    results = []
    for n in names:
        s = build(n, params if len(names) == 1 else (cfg.strategy.params if n == cfg.strategy.name else None))
        r = run_backtest(c, s, cfg.risk, timeframe=tf, starting_equity=cfg.paper_starting_quote,
                         lookback=cfg.lookback_bars, amount_precision=m.amount_precision)
        results.append(r)
    results.sort(key=lambda r: r.score, reverse=True)
    if _out([r.summary() | ({"trades_detail": [t.__dict__ for t in r.trade_list]} if a.trades else {})
             for r in results], a.json):
        return
    print(f"{a.symbol} {tf}, {len(c)} bars ({a.days}d), fee {cfg.risk.fee_rate*100:.2f}%/side, "
          f"buy&hold {results[0].buy_hold_pct:+.2f}%")
    print(f"{'strategy':<58}{'return%':>9}{'maxDD%':>8}{'trades':>7}{'win%':>6}{'PF':>6}{'sharpe':>8}{'score':>7}")
    for r in results:
        pf = "inf" if r.profit_factor == float("inf") else f"{r.profit_factor:.2f}"
        print(f"{r.strategy[:57]:<58}{r.total_return_pct:>9.2f}{r.max_drawdown_pct:>8.2f}{r.trades:>7}"
              f"{r.win_rate*100:>6.0f}{pf:>6}{r.sharpe:>8.2f}{r.score:>7.2f}")


def cmd_optimize(a):
    cfg = _cfg(a)
    j = Journal(cfg.data_path / "journal.db")
    syms = [a.symbol] if a.symbol else cfg.symbols
    for s in syms:
        res = learning.optimize(_public(cfg), j, cfg, s)
        if _out(res, a.json):
            continue
        print(f"{s}: {res['reason']}")
        for r in res.get("leaderboard", [])[:10]:
            t = r["test"]
            flag = "*" if r["current"] else " "
            print(f" {flag} {r['strategy']:<20}{json.dumps(r['params']):<48} test {t['total_return_pct']:>7.2f}% "
                  f"dd {t['max_drawdown_pct']:>6.2f}% trades {t['trades']:>3} score {t['score']:>6.2f}")


def cmd_run(a):
    cfg = _cfg(a)
    live = bool(a.live)
    if live:
        if cfg.mode != "live":
            sys.exit("refusing: --live given but config mode is 'paper'. Set `mode: live` in the config too.")
        if not os.environ.get("WALLEX_API_KEY"):
            sys.exit("refusing: WALLEX_API_KEY is not set (.env)")
        r = cfg.risk
        print("LIVE TRADING with real money on", cfg.exchange.name, cfg.symbols, cfg.timeframe)
        print(f"  risk/trade {r.risk_per_trade_pct}%  max position {r.max_position_pct}%  "
              f"max order {r.max_order_quote:,.0f}  daily loss stop {r.max_daily_loss_pct}%")
        print(f"  Claude review: {'on' if cfg.review.enabled else 'OFF'} (on_error={cfg.review.on_error})")
        if not a.yes and input("Type LIVE to continue: ").strip() != "LIVE":
            sys.exit("aborted")
    elif cfg.mode == "live":
        print("note: config says live, but --live was not given -> running in PAPER mode")
        cfg.mode = "paper"
    from .engine import Engine
    eng = Engine(cfg, live=live)
    if cfg.dashboard.enabled and not a.no_dashboard:
        from .dashboard.server import serve
        from .dashboard.server import default_agents
        serve(eng.journal, cfg.dashboard.host, cfg.dashboard.port, shared=eng.shared,
              max_calls=cfg.rates.nerkh_max_calls_per_day,
              agents=default_agents(eng.journal, cfg.exchange.name))
        print(f"dashboard: http://{cfg.dashboard.host}:{cfg.dashboard.port}")
    print(f"running ({'LIVE' if live else 'paper'}), journal at {cfg.data_path}. Ctrl+C to stop.")
    try:
        eng.run_forever()
    except KeyboardInterrupt:
        eng.journal.event("engine", "stopped by user")
        print("stopped")


def cmd_review(a):
    """Ask Claude to review a hypothetical entry on SYMBOL right now (one Claude call)."""
    cfg = _cfg(a)
    cfg.mode = "paper"
    from .engine import Engine
    from .llm import LLMError, review_trade
    from .models import Action, Signal
    eng = Engine(cfg, live=False)
    if eng.llm is None:
        sys.exit("no Claude backend: set ANTHROPIC_API_KEY or install/log in to the `claude` CLI")
    now = time.time()
    tf_sec = TIMEFRAMES[cfg.timeframe]
    c = closed_only(eng.ex.candles(a.symbol, cfg.timeframe, int(now - cfg.lookback_bars * tf_sec), int(now)),
                    cfg.timeframe, now)
    strat = eng._active_strategy(a.symbol)
    sig = strat.evaluate(c)
    if sig.action != Action.BUY:
        sig = Signal(Action.BUY, strat.name, f"manual review request (strategy says {sig.action.value}: "
                                             f"{sig.reason or 'no signal'})", 0.0)
    book, m = eng.ex.orderbook(a.symbol), eng.data_ex.market(a.symbol)
    equity = cfg.paper_starting_quote
    size = eng.risk.size_entry(equity=equity, free_quote=equity, price=book.best_ask, atr=ind.atr(c)[-1],
                               amount_precision=m.amount_precision, fee_rate=cfg.risk.fee_rate)
    ctx = eng._review_context(a.symbol, strat, sig, "manual", c, ind.snapshot(c), book, m, size,
                              book.best_ask, {"equity": equity, "drawdown": 0.0}, 1.0, [])
    try:
        r = review_trade(eng.llm, ctx)
    except LLMError as e:
        sys.exit(f"review failed: {e}")
    call = eng.journal.rows("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1")[0]
    if _out({"review": r, "backend": eng.llm.name, "call": call}, a.json):
        return
    print(f"{a.symbol} {cfg.timeframe} via {eng.llm.name}: {r['decision'].upper()} "
          f"(confidence {r['confidence']:.0%})  [{call['duration_ms']/1000:.1f}s, "
          f"{call['input_tokens']} in / {call['output_tokens']} out tokens]")
    print(r["reasoning"])
    for k in r.get("key_risks", []):
        print(f"  - {k}")


def cmd_rates(a):
    """Latest stored reference prices; --refresh spends ONE nerkh.io call if the quota allows."""
    cfg = _cfg(a)
    from .marketdata import HEADLINE, NerkhClient, shared_store
    store = shared_store(cfg.data_dir)
    nk = NerkhClient(store, max_calls_per_day=cfg.rates.nerkh_max_calls_per_day)
    if a.refresh:
        if not nk.enabled:
            sys.exit("NERKH_API_TOKEN is not set in .env")
        print("refreshed" if nk.refresh() else "not refreshed (quota used or error; see events)")
    latest = store.get("nerkh_latest") or {}
    out = {"ts": latest.get("ts"), "calls_last_24h": nk.calls_last_24h(),
           "max_calls_per_day": nk.max_calls, "prices": {k: latest.get("prices", {}).get(k) for k in HEADLINE}}
    if not _out(out, a.json):
        print(f"nerkh.io calls in last 24h: {out['calls_last_24h']}/{nk.max_calls}; "
              f"last refresh: {time.ctime(out['ts']) if out['ts'] else 'never'}")
        for k, v in out["prices"].items():
            if v:
                print(f"  {k:<14}{v['price']:>18,.2f}   24h {v.get('change_24h_pct')}")


def cmd_research(a):
    """Backtest the core trend allocation on long daily history (Binance), the same rules the
    live allocator uses. Every variant run is logged so data-mining is visible."""
    from . import research as R
    from .marketdata import shared_store
    cfg = _cfg(a)
    store = shared_store(cfg.data_dir)
    weights = {}
    for part in a.assets.split(","):
        sym, w = part.split(":")
        weights[sym.strip().upper()] = float(w)
    series = {s: R.load_daily(s, start=a.start, cache_dir=Path(cfg.data_dir) / "research_cache") for s in weights}
    days, closes = R.align(series)
    first = next(i for i in range(len(days)) if all(closes[s][i] for s in weights))
    start = first + max(a.sma, 200)
    grid = [(n, b) for n in (50, 75, 100, 125, 150, 200) for b in (0, 1, 2, 3, 5)] if a.grid else [(a.sma, a.band)]
    rows = []
    for n, b in grid:
        for cost in (0.002, 0.0045):
            fn = R.core_weights_fn(closes, weights, n, b / 100, a.drift / 100)
            rep = R.report(R.simulate(days, closes, fn, cost, start=start))
            R.log_trial(store, "core", {"assets": weights, "sma": n, "band": b, "drift": a.drift}, rep, cost)
            rows.append(((n, b, cost), rep))
    hold_btc = R.report(R.simulate(days, closes, lambda i, w: {next(iter(weights)): 1.0}, 0.0, start=start))
    mix = R.report(R.simulate(days, closes, lambda i, w: dict(weights) if (i % 30 == 0 or not w) else w,
                              0.002, start=start))
    trials = R.trial_count(store, "core")
    main = [r for (k, r) in rows if k[2] == 0.002]
    best = max(main, key=lambda r: r["sharpe"])
    dsr = R.deflated_sharpe(best["daily_returns"], trials, [r["sharpe"] / (365 ** 0.5) for r in main])
    out = {"assets": weights, "period": [str(R.dt.date.fromordinal(719163 + days[start])),
                                         str(R.dt.date.fromordinal(719163 + days[-1]))],
           "results": [{"sma": k[0], "band_pct": k[1], "cost_per_side": k[2],
                        **{x: y for x, y in r.items() if x != "daily_returns"}} for k, r in rows],
           "benchmarks": {"hold_first_asset": {x: y for x, y in hold_btc.items() if x != "daily_returns"},
                          "hold_mix_monthly_rebalance": {x: y for x, y in mix.items() if x != "daily_returns"}},
           "variants_tried_ever": trials, "deflated_sharpe_best": dsr}
    if _out(out, a.json):
        return
    print(f"core trend: {weights}  {out['period'][0]} -> {out['period'][1]}  (gold = PAXG history)")
    print(f"{'SMA':>4}{'band%':>6}{'cost':>7} | {'CAGR%':>6}{'maxDD%':>7}{'Sharpe':>7}{'trd/yr':>7} | per year")
    for (n, b, c), r in rows:
        yrs = " ".join(f"{y}:{v:+.0f}" for y, v in r["years"].items())
        print(f"{n:>4}{b:>6}{c*100:>6.2f}% | {r['cagr_pct']:>6.1f}{r['max_dd_pct']:>7.1f}{r['sharpe']:>7.2f}"
              f"{r['trades_per_year']:>7.1f} | {yrs}")
    for name, r in (("hold first asset", hold_btc), ("hold the mix", mix)):
        print(f"benchmark {name:<17}: CAGR {r['cagr_pct']}%  maxDD {r['max_dd_pct']}%  Sharpe {r['sharpe']}")
    print(f"variants tried so far: {trials}; deflated Sharpe of the best: {dsr} "
          f"(> 0.95 convincing, ~0.5 could be luck)")


def cmd_migrate_quote(a):
    cfg = _cfg(a)
    j = Journal(cfg.data_path / "journal.db")
    for line in j.migrate_quote(a.to.upper(), dry_run=a.dry_run):
        print("-", line)
    if a.dry_run:
        print("(nothing changed; run again without --dry-run after backing up", cfg.data_path, ")")


PURPOSE_LABEL = {"review": "trade reviews", "macro": "news channels", "signals": "signal channels",
                 "post_mortem": "lessons", "lesson": "lessons"}


def cmd_llm_cost(a):
    """Estimated money spent on Claude calls (API prices; the subscription covers them)."""
    from .dashboard.summary import llm_usage
    cfg = _cfg(a)
    j = Journal(cfg.data_path / "journal.db")
    now = time.time()
    since = int(now - a.days * 86400)
    u = llm_usage(j, since)
    rate = j.rows("SELECT usdt_tmn FROM equity WHERE usdt_tmn IS NOT NULL ORDER BY ts DESC LIMIT 1")
    rate = rate[0]["usdt_tmn"] if rate else None
    u["days"], u["usdt_tmn"] = a.days, rate
    u["cost_toman"] = u["cost_usd"] * rate if rate else None
    if _out(u, a.json):
        return
    tmn = lambda usd: f" (~{usd * rate:,.0f} Toman)" if rate else ""
    covered = (now - max(since, u["first_ts"])) / 86400 if u["first_ts"] else 0
    print(f"Claude usage, last {a.days:g} day(s) - estimated at API prices; your subscription pays for it")
    print(f"  calls     : {u['calls']} ({u['failed']} failed)  tokens in/out: {u['input_tokens']:,} / {u['output_tokens']:,}")
    print(f"  total     : ${u['cost_usd']:.2f}{tmn(u['cost_usd'])}")
    if u["calls"] and covered > 0:
        per_day = u["cost_usd"] / max(covered, 1.0)
        print(f"  per day   : ${per_day:.2f}{tmn(per_day)}   per month ~ ${per_day * 30:.2f}")
    if u["by_purpose"]:
        print("  by purpose:")
        for r in u["by_purpose"]:
            print(f"    {PURPOSE_LABEL.get(r['purpose'], r['purpose']):<16} {r['calls']:>4} calls  ${r['cost_usd']:.2f}")
    if len(u["by_day"]) > 1:
        print("  by day (UTC):")
        for r in u["by_day"]:
            print(f"    {r['day']}  {r['calls']:>4} calls  ${r['cost_usd']:.2f}")


def cmd_dashboard(a):
    cfg = _cfg(a)
    from .dashboard.server import serve
    from .marketdata import shared_store
    j = Journal(cfg.data_path / "journal.db")
    print(f"dashboard ({cfg.mode} journal): http://{cfg.dashboard.host}:{cfg.dashboard.port}")
    from .dashboard.server import default_agents
    serve(j, cfg.dashboard.host, cfg.dashboard.port, background=False, shared=shared_store(cfg.data_dir),
          max_calls=cfg.rates.nerkh_max_calls_per_day, agents=default_agents(j, cfg.exchange.name))


def cmd_status(a):
    cfg = _cfg(a)
    from .dashboard.server import snapshot
    s = snapshot(Journal(cfg.data_path / "journal.db"))
    out = {k: s[k] for k in ("status", "positions", "stats", "calibration", "channels", "active_params")}
    out["recent_decisions"] = s["decisions"][:10]
    out["lessons"] = [l["text"] for l in s["lessons"][:10]]
    out["recent_events"] = s["events"][:15]
    if not _out(out, a.json):
        print(json.dumps(out, indent=2, ensure_ascii=False, default=str))


def cmd_balance(a):
    cfg = _cfg(a)
    ex = create_exchange(cfg.exchange.name, api_key=os.environ.get("WALLEX_API_KEY"),
                         base_url=cfg.exchange.base_url)
    bal = {k: {"free": v.free, "locked": v.locked} for k, v in ex.balances().items() if v.total > 0}
    if not _out(bal, a.json):
        for k, v in sorted(bal.items()):
            print(f"{k:<8} free {v['free']:>20,.8g}  locked {v['locked']:>16,.8g}")


def cmd_kill(a):
    cfg = _cfg(a)
    (cfg.data_path / "KILL").write_text(str(int(time.time())))
    Journal(cfg.data_path / "journal.db").event("engine", "kill switch ON (no new entries)", "warning")
    print(f"kill switch ON for {cfg.mode}: no new entries; exits and stops still work. "
          f"`tradebot flatten` closes positions.")


def cmd_resume(a):
    cfg = _cfg(a)
    (cfg.data_path / "KILL").unlink(missing_ok=True)
    j = Journal(cfg.data_path / "journal.db")
    j.set("loss_streak_reset_at", int(time.time()))
    j.event("engine", "resumed: kill switch off, losing-streak pause cleared")
    print("resumed")


def cmd_flatten(a):
    cfg = _cfg(a)
    live = bool(a.live)
    if live and (cfg.mode != "live" or not os.environ.get("WALLEX_API_KEY")):
        sys.exit("refusing: live flatten needs mode: live and WALLEX_API_KEY")
    if not live:
        cfg.mode = "paper"
    from .engine import Engine
    (cfg.data_path / "KILL").write_text(str(int(time.time())))   # or the core would buy straight back
    Engine(cfg, live=live).flatten(a.symbol)
    print("flatten requested; see `tradebot status`")


def cmd_lessons(a):
    cfg = _cfg(a)
    ls = Journal(cfg.data_path / "journal.db").active_lessons(100)
    if not _out(ls, a.json):
        for l in ls:
            print(f"- {l['text']}")


def cmd_blocks(a):
    """Event blocks: coins the agent must not buy now (see blocks.py)."""
    from .blocks import BLOCK_KINDS, EventBlocks
    cfg = _cfg(a)
    b = EventBlocks(cfg.events.path)
    if a.action == "add":
        if not a.asset or a.kind not in BLOCK_KINDS:
            raise SystemExit(f"usage: tradebot blocks add ASSET --kind {'|'.join(BLOCK_KINDS)} --days N [--note TEXT]")
        b.add(a.asset, a.kind, a.days, a.note)
    elif a.action == "remove":
        print("removed", b.remove(a.asset, a.kind if a.kind != "manual" or not a.asset else None))
    elif a.action == "refresh":
        print("refreshed:", b.refresh())
    rows = b.active()
    if not _out(rows, a.json):
        mode = "ENFORCED" if cfg.events.enforce else "log-only" if cfg.events.enabled else "off"
        print(f"event blocks ({mode}): {len(rows)} active")
        for r in rows:
            print(f"  {r['asset']:10} {r['kind']:12} until {time.strftime('%Y-%m-%d', time.gmtime(r['until']))}  "
                  f"{'exit+block' if r['kind'] in ('delisting', 'hack', 'monitoring') else 'block     '}  {r['detail']}")


def cmd_derivlog(a):
    from .derivlog import DerivLog
    cfg = _cfg(a)
    s = DerivLog(cfg.derivlog.path, cfg.derivlog.max_symbols).summary()
    if not _out(s, a.json):
        f = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) if ts else "-"   # noqa: E731
        print(f"futures data: {s['rows']:,} rows, {s['symbols']} symbols, {f(s['first_ts'])} .. {f(s['last_ts'])} UTC")
        print("daily series:", ", ".join(f"{k} {v} days" for k, v in sorted(s["daily_points"].items())) or "none yet")


def cmd_signals_login(a):
    """Two steps, no prompts:  --phone +98912...  (Telegram sends a code)  then  --code 12345."""
    cfg = _cfg(a)
    from .signals.sources import TelegramSource
    tg = TelegramSource(channels=[], state_dir=cfg.data_path)
    if a.phone:
        tg.send_code(a.phone)
        print("Telegram sent a login code to your Telegram app (or SMS). Now run:\n"
              "  tradebot signals-login --code <code>   (add --password <pw> if you use 2-step verification)")
    elif a.code:
        who = tg.sign_in(a.code, a.password)
        print(f"logged in to Telegram as {who}; session saved (owner-only file) in {cfg.data_path}")
    else:
        print("logged in" if tg.is_authorized() else "not logged in: run with --phone first")


def cmd_signals_add(a):
    """Append a post to the file inbox (testing, or bridging any platform by hand)."""
    cfg = _cfg(a)
    path = next((s["path"] for s in cfg.signals.sources if s.get("type") == "file"), None)
    if not path:
        sys.exit("no `file` signal source in config")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"channel": a.channel, "id": str(time.time_ns()), "ts": int(time.time()),
                            "text": a.text}, ensure_ascii=False) + "\n")
    print("added to", path)


def main(argv=None):
    p = argparse.ArgumentParser(prog="tradebot", description="Self-improving trading agent")
    p.add_argument("-c", "--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        sp.add_argument("--mode", choices=["paper", "live"], help="which journal to use")
        return sp

    sp = add("markets", cmd_markets, "list markets by 24h volume")
    sp.add_argument("--quote", default="")
    sp.add_argument("--top", type=int, default=25)
    sp = add("analyze", cmd_analyze, "indicators + every strategy's signal for a symbol")
    sp.add_argument("symbol")
    sp.add_argument("-t", "--timeframe")
    sp = add("backtest", cmd_backtest, "backtest a strategy (or all) on recent history")
    sp.add_argument("symbol")
    sp.add_argument("-s", "--strategy", help=f"one of {sorted(REGISTRY)} or 'all'")
    sp.add_argument("-t", "--timeframe")
    sp.add_argument("-d", "--days", type=float, default=90)
    sp.add_argument("-p", "--params", help='JSON, e.g. \'{"fast": 8, "slow": 50}\'')
    sp.add_argument("--trades", action="store_true", help="include each trade in --json output")
    sp = add("optimize", cmd_optimize, "run the walk-forward self-improvement step now")
    sp.add_argument("symbol", nargs="?")
    sp = add("run", cmd_run, "start the agent (paper unless --live)")
    sp.add_argument("--live", action="store_true", help="trade real money (needs mode: live in config)")
    sp.add_argument("--yes", action="store_true", help="skip the typed LIVE confirmation")
    sp.add_argument("--no-dashboard", action="store_true")
    sp = add("review", cmd_review, "ask Claude to review a hypothetical entry now (1 call)")
    sp.add_argument("symbol")
    sp = add("migrate-quote", cmd_migrate_quote, "switch a journal to another account currency (agent stopped)")
    sp.add_argument("--to", default="USDT")
    sp.add_argument("--dry-run", action="store_true")
    sp = add("research", cmd_research, "backtest the core trend allocation on long daily history")
    sp.add_argument("what", choices=["core"])
    sp.add_argument("--assets", default="BTCUSDT:0.5,XAUTUSDT:0.3")
    sp.add_argument("--sma", type=int, default=100)
    sp.add_argument("--band", type=float, default=2)
    sp.add_argument("--drift", type=float, default=10)
    sp.add_argument("--start", default="2019-09-01")
    sp.add_argument("--grid", action="store_true", help="SMA 50-200 x band 0-5% robustness grid")
    sp = add("rates", cmd_rates, "free-market USD, gold, coins (nerkh.io; max 6 calls/day)")
    sp.add_argument("--refresh", action="store_true", help="spend one nerkh.io call now (quota permitting)")
    sp = add("llm-cost", cmd_llm_cost, "estimated money spent on Claude calls over the last N days")
    sp.add_argument("--days", type=float, default=7, help="how many days back (default 7)")
    add("dashboard", cmd_dashboard, "serve the read-only dashboard for a journal")
    add("status", cmd_status, "positions, P&L, recent decisions, lessons")
    add("balance", cmd_balance, "exchange balances (needs WALLEX_API_KEY)")
    add("kill", cmd_kill, "stop opening new positions")
    add("resume", cmd_resume, "clear kill switch and losing-streak pause")
    sp = add("flatten", cmd_flatten, "sell open positions now")
    sp.add_argument("--symbol")
    sp.add_argument("--live", action="store_true")
    add("lessons", cmd_lessons, "lessons the agent has learned")
    sp = add("blocks", cmd_blocks, "event blocks: coins not to buy now (list | add | remove | refresh)")
    sp.add_argument("action", nargs="?", default="list", choices=["list", "add", "remove", "refresh"])
    sp.add_argument("asset", nargs="?", default="")
    sp.add_argument("--kind", default="manual")
    sp.add_argument("--days", type=float, default=30)
    sp.add_argument("--note", default="")
    add("derivlog", cmd_derivlog, "what the futures/sentiment data recorder has saved so far")
    sp = add("signals-login", cmd_signals_login, "one-time Telegram login for channel reading")
    sp.add_argument("--phone", help="international format, e.g. +98912...")
    sp.add_argument("--code", help="the login code Telegram sent you")
    sp.add_argument("--password", help="only if the account has two-step verification")
    sp = add("signals-add", cmd_signals_add, "add a channel post to the file inbox")
    sp.add_argument("channel")
    sp.add_argument("text")

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    a.fn(a)


if __name__ == "__main__":
    main()
