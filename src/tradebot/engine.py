"""The trading loop.

Per tick, for every symbol:
  manage the open position (stop / take-profit / trailing / strategy exit)  -> never reviewed
  on each newly CLOSED bar while flat: strategy signal (or a trusted channel call)
     -> guards (kill switch, stale data, market hours, circuit breakers, spread)
     -> risk sizing (with de-risking multipliers)
     -> Claude review (veto only)
     -> marketable limit order, wait, cancel remainder
Housekeeping on timers: channel ingest/scoring, post-mortems, veto counterfactuals, walk-forward
optimisation. Everything is written to the journal, which the dashboard reads.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone

import httpx
from pathlib import Path

from . import indicators as ind
from . import learning
from .config import Config
from .exchange import Exchange, ExchangeError, PaperExchange, create_exchange
from .exchange.base import TIMEFRAMES, closed_only
from .journal import Journal
from .marketdata import NerkhClient, shared_store
from .llm import LLMError, make_llm, review_trade
from .models import Action, OrderBook, Position, Side
from .portfolio import estimate_fill, plan_funding, trend_score
from .risk import RiskManager, round_down
from .signals import SignalService, build_sources
from .signals.macro import MacroService
from .strategies import build

log = logging.getLogger(__name__)


def utc_day_start(ts: float) -> int:
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


class Engine:
    def __init__(self, cfg: Config, live: bool = False):
        self.cfg = cfg
        self.live = live
        self.data_ex: Exchange = create_exchange(
            cfg.exchange.name, api_key=os.environ.get("WALLEX_API_KEY") if live else None,
            base_url=cfg.exchange.base_url, timeout=cfg.exchange.timeout)
        self.journal = Journal(cfg.data_path / "journal.db")
        markets = self.data_ex.markets()
        missing = [s for s in cfg.symbols if s not in markets]
        if missing:
            raise ValueError(f"symbols not found on {cfg.exchange.name}: {missing}")
        quotes = {markets[s].quote for s in cfg.symbols}
        if len(quotes) != 1:
            raise ValueError(f"all symbols must share one quote currency, got {quotes}")
        self.quote = quotes.pop()
        if live:
            self.ex = self.data_ex
        else:
            self.ex = PaperExchange(self.data_ex, self.quote, cfg.paper_starting_quote,
                                    cfg.risk.fee_rate, cfg.data_path / "paper_balances.json",
                                    starting_balances=cfg.paper_starting_balances)
        self.risk = RiskManager(cfg.risk)
        need_llm = cfg.review.enabled or cfg.signals.enabled or cfg.learning.post_mortem
        L = cfg.llm
        llm_kw = dict(journal=self.journal, max_calls_per_day=L.max_calls_per_day, cli_path=L.cli_path,
                      sandbox=Path(cfg.data_dir) / "claude_sandbox", timeout=L.timeout_seconds)
        # One short, tool-less Claude call per trigger; the engine (not Claude) places orders.
        self.llm = make_llm(L.backend, cfg.review.model, cfg.review.effort, **llm_kw) if need_llm else None
        self.parse_llm = (make_llm(L.backend, cfg.signals.parse_model, "low", **llm_kw)
                          if cfg.signals.enabled else None)
        if need_llm and self.llm is None:
            self.journal.event("review", "no Claude backend found (no ANTHROPIC_API_KEY and no `claude` "
                                         "CLI) - entries will follow review.on_error", "warning")
        self.signals = None
        self.macro = None
        if cfg.signals.enabled:
            S = cfg.signals
            sources = build_sources(S.sources, cfg.data_path)
            sig = [x for x in sources if x.role == "signals"]
            mac = [x for x in sources if x.role == "macro"]
            if sig:
                self.signals = SignalService(self.journal, sig, self.parse_llm, self.data_ex, self.quote,
                                             S.parse_min_batch, S.parse_max_wait_minutes)
            if mac:
                self.macro = MacroService(self.journal, mac, self.parse_llm, self.data_ex,
                                          S.macro_min_batch, S.macro_max_wait_minutes)
        self.shared = shared_store(cfg.data_dir)
        self.nerkh = (NerkhClient(self.shared, max_calls_per_day=cfg.rates.nerkh_max_calls_per_day)
                      if cfg.rates.nerkh_enabled else None)
        self.kill_file = cfg.data_path / "KILL"
        self._timers: dict[str, float] = {}
        self._opt_thread: threading.Thread | None = None
        self._snaps: dict[str, dict] = {}        # latest indicator snapshot per symbol
        self._funding_books: dict[str, OrderBook] = {}
        self._candle_cache: dict[str, tuple[float, list]] = {}  # symbol -> (fetched_at, closed bars)
        self._stats: dict = {}
        self._universe: list[str] = list(self.journal.get("universe_prev", []) or [])
        self.stop_event = threading.Event()

    # ================================================================ loop
    def run_forever(self) -> None:
        self.journal.event("engine", f"started in {'LIVE' if self.live else 'paper'} mode on "
                                     f"{', '.join(self.cfg.symbols)} {self.cfg.timeframe}")
        while not self.stop_event.is_set():
            t0 = time.time()
            try:
                self.tick()
            except ExchangeError as e:
                self.journal.event("exchange", str(e), "error")
            except Exception as e:  # keep running; surface on the dashboard
                log.exception("tick failed")
                self.journal.event("engine", f"tick failed: {e!r}", "error")
            try:
                self.housekeeping()
            except Exception as e:
                log.exception("housekeeping failed")
                self.journal.event("learning", f"housekeeping failed: {e!r}", "error")
            self.stop_event.wait(max(1.0, self.cfg.poll_seconds - (time.time() - t0)))

    def _due(self, name: str, every_s: float) -> bool:
        now = time.time()
        if now - self._timers.get(name, 0) >= every_s:
            self._timers[name] = now
            return True
        return False

    # ================================================================ tick
    def tick(self) -> None:
        now = time.time()
        killed = self.kill_file.exists()
        bal = self.ex.balances()
        markets = self.data_ex.markets()
        try:
            stats = self.data_ex.market_stats()
        except ExchangeError as e:
            self.journal.event("exchange", f"bulk market stats failed: {e}", "warning")
            stats = None
        self._stats = stats or {}
        if stats and self.cfg.universe.enabled and self._due("universe", self.cfg.universe.rescan_minutes * 60):
            self._rescan_universe(stats, markets)
        positions = self.journal.positions()
        active = [s for s in dict.fromkeys([*positions, *self.cfg.symbols, *self._universe]) if s in markets]
        books: dict[str, OrderBook] = {}
        for s in active:
            if s in positions or s not in self._stats:
                books[s] = self.ex.orderbook(s)          # open positions: real depth for stop checks
            else:
                books[s] = self._stats[s].book()          # flat coins: one bulk call covers them all
        self._funding_books = {}
        for a in self.cfg.portfolio.funding_assets:
            fs = f"{a}{self.quote}"
            b = bal.get(a)
            if fs in markets and fs not in books and b and b.total > 0:
                self._funding_books[fs] = self._stats[fs].book() if fs in self._stats else self.ex.orderbook(fs)
        quote_total = bal[self.quote].total if self.quote in bal else 0.0
        account, holdings, usdt_tmn = self._account_value(bal, books, markets)
        equity = account
        self.journal.equity_point(equity, quote_total, account, usdt_tmn)
        if self._due("holdings", 900):
            self.journal.holdings_snapshot(holdings)
        peak = max(self.journal.get("equity_peak", equity), equity)
        self.journal.set("equity_peak", peak)
        day = utc_day_start(now)
        sod = self.journal.get("sod", {})
        if sod.get("day") != day:
            sod = {"day": day, "equity": equity}
            self.journal.set("sod", sod)
        drawdown = (peak - equity) / peak * 100 if peak > 0 else 0.0
        self._reconcile(bal)

        ctx = {"now": now, "equity": equity, "free_quote": bal[self.quote].free if self.quote in bal else 0.0,
               "drawdown": drawdown, "sod_equity": sod["equity"], "killed": killed, "balances": bal,
               "candidates": []}
        status_syms = {}
        for s in active:
            try:
                status_syms[s] = self._process_symbol(s, books[s], ctx)
            except ExchangeError as e:
                self.journal.event("exchange", f"{s}: {e}", "error")
                status_syms[s] = {"error": str(e)}
        if ctx["candidates"]:
            self._select_and_enter(ctx)
        self.journal.set("status", {
            "ts": int(now), "mode": "live" if self.live else "paper", "exchange": self.cfg.exchange.name,
            "timeframe": self.cfg.timeframe, "quote": self.quote, "equity": equity,
            "quote_balance": quote_total, "equity_peak": peak, "drawdown_pct": round(drawdown, 2),
            "day_start_equity": sod["equity"], "killed": killed,
            "review": {"enabled": self.cfg.review.enabled, "model": self.cfg.review.model,
                       "backend": self.llm.name if self.llm else None},
            "symbols": status_syms, "regime": self.journal.get("regime"),
            "universe": {"tracked": len([k for k in self._stats if k.endswith(self.quote)]),
                         "eligible": len(self._universe), "core": list(self.cfg.symbols)},
        })

    def _rescan_universe(self, stats, markets) -> None:
        """Every market is tracked through the bulk call; only liquid ones are eligible to trade."""
        U = self.cfg.universe
        rows = []
        for sym, st in stats.items():
            m = markets.get(sym)
            if not m or m.quote != self.quote or m.base in U.exclude:
                continue
            ok = st.quote_volume_24h >= U.min_volume_24h_quote and (st.spread_pct or 99) <= U.max_spread_pct
            rows.append({"symbol": sym, "volume_24h": st.quote_volume_24h, "spread_pct": st.spread_pct,
                         "change_24h": st.change_24h, "eligible": ok})
        rows.sort(key=lambda r: r["volume_24h"], reverse=True)
        self._universe = [r["symbol"] for r in rows if r["eligible"]][:U.max_symbols]
        self.journal.set("universe", {"ts": int(time.time()), "tracked": len(rows),
                                      "eligible": self._universe, "rows": rows[:60],
                                      "rules": {"min_volume_24h": U.min_volume_24h_quote,
                                                "max_spread_pct": U.max_spread_pct}})
        prev = set(self.journal.get("universe_prev", []))
        added, removed = set(self._universe) - prev, prev - set(self._universe)
        if added or removed:
            self.journal.event("universe", f"{len(rows)} markets tracked, {len(self._universe)} liquid enough"
                                           + (f"; added {sorted(added)}" if added else "")
                                           + (f"; dropped {sorted(removed)}" if removed else ""))
        self.journal.set("universe_prev", self._universe)

    def _account_value(self, bal, books, markets):
        """Value of EVERYTHING in the account (dust included) in the quote currency."""
        usdt = markets.get(f"USDT{self.quote}")
        usdt_px = usdt.last_price if usdt else None
        total, rows = 0.0, []
        for asset, b in bal.items():
            if b.total <= 0:
                continue
            if asset == self.quote:
                px = 1.0
            else:
                sym = f"{asset}{self.quote}"
                book = books.get(sym) or self._funding_books.get(sym)
                if book and book.best_bid:
                    px = book.best_bid
                elif sym in markets:
                    px = markets[sym].last_price
                elif f"{asset}USDT" in markets and usdt_px:
                    px = markets[f"{asset}USDT"].last_price * usdt_px
                else:
                    px = 0.0
            total += b.total * px
            rows.append((asset, b.total, px, b.total * px))
        return total, rows, usdt_px

    def _reconcile(self, bal) -> None:
        """If a position disappeared on the exchange (closed by hand), stop tracking it."""
        if not self.live:
            return
        for s, p in self.journal.positions().items():
            base = self.data_ex.market(s).base
            have = bal[base].total if base in bal else 0.0
            if have < p.qty * 0.5:
                self.journal.event("reconcile", f"{s}: position {p.qty} not found on exchange "
                                                f"(have {have}); dropping it", "warning")
                self.journal.drop_position(s)

    # ============================================================== symbol
    def _closed_candles(self, symbol: str, now: float) -> list:
        """Closed candles for the lookback window, re-downloaded only when a new bar should have
        closed (plus a safety refresh every 15 min). Keeps API load flat as symbols are added."""
        tf_sec = TIMEFRAMES[self.cfg.timeframe]
        cached = self._candle_cache.get(symbol)
        if cached:
            fetched_at, bars = cached
            next_close = (bars[-1].ts + 2 * tf_sec) if bars else 0
            if now < next_close + 20 and now - fetched_at < 900:
                return bars
        if cached and cached[1]:
            # incremental: only the bars since the last one we have (re-fetch that one too)
            old_bars = cached[1]
            fresh = self.ex.candles(symbol, self.cfg.timeframe, old_bars[-1].ts, int(now))
            merged = {b.ts: b for b in old_bars}
            merged.update({b.ts: b for b in fresh})
            bars = [merged[k] for k in sorted(merged)][-self.cfg.lookback_bars:]
        else:
            bars = self.ex.candles(symbol, self.cfg.timeframe,
                                   int(now - self.cfg.lookback_bars * tf_sec), int(now))
        bars = closed_only(bars, self.cfg.timeframe, now)
        self._candle_cache[symbol] = (now, bars)
        return bars

    def _active_strategy(self, symbol: str):
        name, params = learning.current_setup(self.cfg, self.journal, symbol)
        return build(name, params)

    def _process_symbol(self, symbol: str, book: OrderBook, ctx: dict) -> dict:
        now = ctx["now"]
        tf_sec = TIMEFRAMES[self.cfg.timeframe]
        m = self.data_ex.market(symbol)
        candles = self._closed_candles(symbol, now)
        strat = self._active_strategy(symbol)
        st = {"price": book.mid, "bid": book.best_bid, "ask": book.best_ask,
              "spread_pct": round(book.spread_pct or 0, 3), "strategy": strat.describe(),
              "bars": len(candles)}
        if len(candles) < strat.warmup:
            st["note"] = f"warming up ({len(candles)}/{strat.warmup} bars)"
            return st
        last = candles[-1]
        stale = now - (last.ts + tf_sec) > self.cfg.risk.stale_data_bars * tf_sec
        new_bar = self.journal.get(f"last_bar:{symbol}") != last.ts
        atr_now = ind.atr(candles)[-1]
        snap = ind.snapshot(candles)
        self._snaps[symbol] = snap
        st.update({"last_bar": last.ts, "stale": stale, "indicators": snap,
                   "trend_score": trend_score(snap)})
        if stale and self._due(f"stale:{symbol}", 3600):
            self.journal.event("data", f"{symbol}: newest closed bar is from "
                                       f"{datetime.fromtimestamp(last.ts, tz=timezone.utc):%Y-%m-%d %H:%M} UTC "
                                       f"- market data looks stale, entries paused", "warning")

        pos = self.journal.positions().get(symbol)
        adopted_now = False
        if pos is None and self.cfg.portfolio.adopt_holdings:
            pos = self._maybe_adopt(symbol, m, book, ctx["balances"], atr_now)
            adopted_now = pos is not None
        if pos:
            if new_bar and not adopted_now:  # a fresh adoption keeps its wider initial stop
                self.risk.update_trailing(pos, last.high, atr_now)
                self.journal.save_position(pos)
            bid = book.best_bid
            exit_reason = None
            if bid is not None and bid <= pos.stop:
                exit_reason = "stop"
            elif bid is not None and pos.take_profit and bid >= pos.take_profit:
                exit_reason = "take_profit"
            elif new_bar:
                sig = strat.evaluate(candles)
                st["last_signal"] = {"action": sig.action.value, "reason": sig.reason}
                if sig.action == Action.SELL:
                    exit_reason = f"signal: {sig.reason}"
            if new_bar:
                self.journal.set(f"last_bar:{symbol}", last.ts)
            if exit_reason:
                self._exit(symbol, pos, exit_reason, book)
            st["position"] = self.journal.positions().get(symbol).__dict__ if self.journal.positions().get(symbol) else None
            return st

        if not new_bar:
            st["last_signal"] = self.journal.get(f"last_signal:{symbol}")
            return st
        self.journal.set(f"last_bar:{symbol}", last.ts)
        sig = strat.evaluate(candles)
        origin = "strategy"
        if sig.action != Action.BUY and self.signals and self.cfg.signals.can_originate:
            ch = self._trusted_channel_call(m.base)
            if ch:
                sig.action, sig.reason, sig.strength, origin = Action.BUY, ch, 0.5, "channel"
        sig_d = {"action": sig.action.value, "reason": sig.reason, "ts": last.ts, "origin": origin}
        self.journal.set(f"last_signal:{symbol}", sig_d)
        st["last_signal"] = sig_d
        if sig.action != Action.BUY:
            return st

        ctx["candidates"].append({"symbol": symbol, "strat": strat, "sig": sig, "origin": origin,
                                  "candles": candles, "snap": snap, "atr": atr_now, "m": m, "last": last,
                                  "stale": stale, "rank": self._rank(symbol, sig, snap)})
        st["candidate"] = True
        return st

    def _rank(self, symbol, sig, snap) -> float:
        """Higher = better entry candidate: trend strength, then signal strength, then liquidity."""
        vol = self._stats[symbol].quote_volume_24h if symbol in self._stats else 0.0
        return round(trend_score(snap) + 0.05 * sig.strength + 0.01 * math.log10(1 + vol / 1e9), 5)

    def _select_and_enter(self, ctx) -> None:
        """Only the best-ranked signals of this candle go through review and execution; the rest
        are recorded so their outcome can be scored (does the ranking pick winners?)."""
        cands = sorted(ctx["candidates"], key=lambda c: c["rank"], reverse=True)
        n = self.cfg.universe.max_entries_per_bar
        for i, c in enumerate(cands):
            if i < n:
                try:
                    self._try_entry(c, ctx)
                except ExchangeError as ex:
                    self.journal.event("exchange", f"{c['symbol']}: entry failed: {ex}", "error")
                continue
            entry = c["last"].close
            stop = entry - self.cfg.risk.stop_atr_mult * c["atr"]
            tp = entry + self.cfg.risk.take_profit_r * (entry - stop) if self.cfg.risk.take_profit_r > 0 else None
            self.journal.decision(c["symbol"], c["strat"].name, "BUY", c["sig"].reason, "not_selected",
                                  f"ranked {i + 1} of {len(cands)} (rank {c['rank']})",
                                  context={"proposed_trade": {"entry_price": entry, "stop": stop,
                                                              "take_profit": tp}, "rank": c["rank"]})

    def _try_entry(self, c, ctx) -> None:
        symbol, strat, sig, origin = c["symbol"], c["strat"], c["sig"], c["origin"]
        candles, snap, atr_now, m, last, stale = c["candles"], c["snap"], c["atr"], c["m"], c["last"], c["stale"]
        now = ctx["now"]
        book = self.ex.orderbook(symbol)   # real depth before any sizing / slippage decision
        # -------- guards
        cons_losses = self.journal.consecutive_losses()
        block = None
        if ctx["killed"]:
            block = "kill switch is on"
        elif stale:
            block = "market data is stale"
        elif not self.ex.is_market_open(symbol, now):
            block = "market closed"
        elif (book.spread_pct or 99) > self.cfg.risk.max_spread_pct:
            block = f"spread {book.spread_pct:.2f}% > {self.cfg.risk.max_spread_pct}%"
        elif 0 < m.quote_volume_24h < self.cfg.portfolio.min_volume_24h_quote:
            block = f"24h volume {m.quote_volume_24h:,.0f} below liquidity floor"
        elif (len(self.journal.positions()) >= self.cfg.risk.max_open_positions
              and not self.cfg.portfolio.rotation):
            block = f"{self.cfg.risk.max_open_positions} positions already open"
        else:
            block = self.risk.circuit_breaker(
                equity_start_of_day=ctx["sod_equity"],
                realized_today=self.journal.realized_since(utc_day_start(now)),
                trades_today=self.journal.entries_since(utc_day_start(now)),
                consecutive_losses=cons_losses)
        if block:
            self.journal.decision(symbol, strat.name, "BUY", sig.reason, "blocked", block)
            return

        # -------- sizing
        fee_rate = self.ex.taker_fee_rate(symbol) or self.cfg.risk.fee_rate
        active = self.journal.active_params(symbol)
        since_change = None
        if active:
            since_change = self.journal.rows("SELECT COUNT(*) n FROM closed_trades WHERE opened_at>=?",
                                             (active["since"],))[0]["n"]
        mult, mult_why = self.risk.risk_multiplier(drawdown_pct=ctx["drawdown"],
                                                   consecutive_losses=cons_losses,
                                                   trades_since_param_change=since_change)
        entry_px = book.best_ask or last.close
        plan = self._funding_plan(symbol, snap, ctx, fee_rate)
        size = self.risk.size_entry(equity=ctx["equity"], free_quote=plan.available, price=entry_px,
                                    atr=atr_now, amount_precision=m.amount_precision,
                                    fee_rate=fee_rate, min_notional=m.min_notional, risk_mult=mult)
        if size.ok:  # now plan only what this size needs
            need = size.notional * (1 + fee_rate + self.cfg.risk.max_slippage_pct / 100)
            plan = self._funding_plan(symbol, snap, ctx, fee_rate, needed=need)
            if plan.available < need * 0.98:
                size = self.risk.size_entry(equity=ctx["equity"], free_quote=plan.available, price=entry_px,
                                            atr=atr_now, amount_precision=m.amount_precision,
                                            fee_rate=fee_rate, min_notional=m.min_notional, risk_mult=mult)
        if not size.ok:
            self.journal.decision(symbol, strat.name, "BUY", sig.reason, "risk_blocked", size.reason)
            return
        if len(self.journal.positions()) >= self.cfg.risk.max_open_positions and not any(
                l.kind == "rotation" for l in plan.legs):
            self.journal.decision(symbol, strat.name, "BUY", sig.reason, "blocked",
                                  f"{self.cfg.risk.max_open_positions} positions already open")
            return
        _, slip, filled = estimate_fill(book, Side.BUY, size.qty)
        if filled < 0.999 or slip > self.cfg.risk.max_slippage_pct:
            self.journal.decision(symbol, strat.name, "BUY", sig.reason, "risk_blocked",
                                  f"order book too thin: est. slippage {slip:.2f}%, fillable {filled:.0%}")
            return

        context = self._review_context(symbol, strat, sig, origin, candles, snap, book, m, size,
                                       entry_px, ctx, mult, mult_why)
        context["funding_plan"] = plan.to_dict()
        context["estimated_entry_slippage_pct"] = slip
        # -------- Claude review
        review = None
        if self.cfg.review.enabled:
            try:
                if self.llm is None:
                    raise LLMError("no Claude backend available")
                review = review_trade(self.llm, context)
            except (LLMError, ValueError) as e:
                review = {"decision": "approve" if self.cfg.review.on_error == "approve" else "reject",
                          "confidence": 0.0 if self.cfg.review.on_error == "reject" else 1.0,
                          "reasoning": f"review unavailable: {e}", "key_risks": [], "lessons_applied": []}
                self.journal.event("review", f"{symbol}: review failed ({e}); on_error="
                                             f"{self.cfg.review.on_error}", "warning")
            if review["decision"] != "approve" or review["confidence"] < self.cfg.review.min_confidence:
                self.journal.decision(symbol, strat.name, "BUY", sig.reason, "vetoed",
                                      review.get("reasoning", ""), review, context)
                return

        did = self.journal.decision(symbol, strat.name, "BUY", sig.reason, "approved", size.reason,
                                    review, context)
        self._fund(plan)
        self._enter(symbol, size, self.ex.orderbook(symbol), strat.name, did, sig.reason)
        return

    # ============================================================ portfolio
    def _maybe_adopt(self, symbol, m, book, bal, atr_now) -> Position | None:
        """Coins already in the account become managed positions (wider stop, no target)."""
        b = bal.get(m.base)
        bid = book.best_bid
        if not b or not bid or not atr_now:
            return None
        qty = round_down(b.free, m.amount_precision)
        if qty * bid < max(self.cfg.risk.min_order_quote, m.min_notional):
            return None
        stop = bid - self.cfg.portfolio.adopted_stop_atr_mult * atr_now
        pos = Position(symbol=symbol, qty=qty, entry_price=bid, stop=stop, take_profit=None,
                       highest=bid, opened_at=int(time.time()), strategy="adopted",
                       risk_per_unit=bid - stop)
        self.journal.save_position(pos)
        self.journal.event("portfolio", f"adopted existing {qty} {m.base} (~{qty * bid:,.0f} {m.quote}) "
                                        f"as a managed position, stop {stop:,.0f}")
        return pos

    def _funding_plan(self, symbol, snap, ctx, fee_rate, needed: float | None = None):
        P = self.cfg.portfolio
        bal = ctx["balances"]
        funding = []
        for fs, fb in self._funding_books.items():
            m = self.data_ex.market(fs)
            b = bal.get(m.base)
            if b and fb.best_bid:
                funding.append({"symbol": fs, "base_free": b.free, "bid": fb.best_bid,
                                "amount_precision": m.amount_precision})
        rotation = []
        if P.rotation:
            for s, p in self.journal.positions().items():
                if s == symbol or s not in self._snaps:
                    continue
                m = self.data_ex.market(s)
                b = bal.get(m.base)
                bid = self._snaps[s].get("close")
                if b and bid:
                    rotation.append({"symbol": s, "base_free": min(b.free, p.qty), "bid": bid,
                                     "amount_precision": m.amount_precision,
                                     "score": trend_score(self._snaps[s])})
        # exposure cap: how much more may be invested in total
        invested = sum(p.qty * (self._snaps.get(s, {}).get("close") or p.entry_price)
                       for s, p in self.journal.positions().items())
        room = ctx["equity"] * P.max_capital_pct / 100 - invested
        if needed is None:
            needed = float("inf")
        plan = plan_funding(needed_quote=needed, free_quote=ctx["free_quote"], funding=funding,
                            rotation=rotation, fee_rate=fee_rate,
                            min_order_quote=self.cfg.risk.min_order_quote, buy_score=trend_score(snap),
                            rotation_margin=P.rotation_margin)
        rot = sum(l.est_quote for l in plan.legs if l.kind == "rotation")
        cap = room + rot
        if plan.available > cap:
            plan.free_quote = max(0.0, plan.free_quote - (plan.available - cap))
        return plan

    def _fund(self, plan) -> None:
        for leg in plan.legs:
            book = self.ex.orderbook(leg.symbol)
            if leg.kind == "rotation":
                pos = self.journal.positions().get(leg.symbol)
                if pos:
                    self._exit(leg.symbol, pos, f"rotation ({leg.note})", book, qty=leg.qty)
                continue
            order = self._execute(leg.symbol, Side.SELL, leg.qty, book)
            if order.executed_qty > 0:
                fee = order.executed_quote * (self.ex.taker_fee_rate(leg.symbol) or self.cfg.risk.fee_rate)
                self.journal.fill(leg.symbol, "SELL", order.executed_qty, order.avg_price, fee,
                                  order.client_id, "funding", "raise quote for entry")
                self.journal.event("portfolio", f"sold {order.executed_qty} {leg.symbol} "
                                                f"@ {order.avg_price:,.2f} to fund an entry")

    def _trusted_channel_call(self, asset: str) -> str | None:
        for o in self.signals.opinions_for(asset, self.cfg.signals.max_age_hours):
            tr = o["channel_track_record"]
            if (o["direction"] == "long" and tr["scored"] >= 5
                    and tr["reliability"] >= self.cfg.signals.min_reliability):
                return f"channel {o['channel']} (reliability {tr['reliability']}): {o['summary']}"
        return None

    def _review_context(self, symbol, strat, sig, origin, candles, snap, book, m, size, entry_px,
                        ctx, mult, mult_why) -> dict:
        bars = [[datetime.fromtimestamp(c.ts, tz=timezone.utc).strftime("%m-%d %H:%M"),
                 c.open, c.high, c.low, c.close, round(c.volume, 6)] for c in candles[-30:]]
        lb = self.journal.get(f"leaderboard:{symbol}") or {}
        oos = next((r["test"] for r in lb.get("rows", []) if r.get("current")), None)
        usdt = self.data_ex.markets().get("USDTTMN")
        recent = self.journal.rows("SELECT strategy, r_multiple, exit_reason, closed_at FROM closed_trades "
                                   "ORDER BY id DESC LIMIT 10")
        return {
            "symbol": symbol, "asset_class": m.asset_class.value, "timeframe": self.cfg.timeframe,
            "origin": origin, "strategy": strat.describe(), "signal_reason": sig.reason,
            "signal_strength": sig.strength,
            "proposed_trade": {
                "entry_price": entry_px, "stop": size.stop, "take_profit": size.take_profit,
                "qty": size.qty, "notional": size.notional, "risk_amount": size.risk_amount,
                "risk_pct_of_equity": round(size.risk_amount / ctx["equity"] * 100, 3) if ctx["equity"] else None,
                "stop_distance_pct": round((entry_px - size.stop) / entry_px * 100, 3),
                "risk_multiplier": mult, "risk_multiplier_reasons": mult_why, "sizing_note": size.reason},
            "indicators": snap, "recent_bars_ohlcv": bars,
            "market": {"spread_pct": round(book.spread_pct or 0, 3), "change_24h_pct": m.change_24h,
                       "quote_volume_24h": m.quote_volume_24h,
                       "usdt_tmn_change_24h_pct": usdt.change_24h if usdt else None,
                       "regime": self.journal.get("regime")},
            "expert_opinions": self.signals.opinions_for(m.base, self.cfg.signals.max_age_hours) if self.signals else [],
            "macro_view_from_news_channels": self.journal.get("macro_view") if self.macro else None,
            "lessons": [l["text"] for l in self.journal.active_lessons(self.cfg.learning.max_lessons)],
            "your_veto_calibration": learning.calibration(self.journal),
            "strategy_out_of_sample_test": oos,
            "recent_closed_trades": recent,
            "account": {"equity": ctx["equity"], "drawdown_pct": round(ctx["drawdown"], 2)},
        }

    # =========================================================== execution
    def _execute(self, symbol: str, side: Side, qty: float, book: OrderBook):
        slip = self.cfg.risk.max_slippage_pct / 100
        ref = book.best_ask if side == Side.BUY else book.best_bid
        if ref is None:
            raise ExchangeError(f"{symbol}: empty order book")
        limit = ref * (1 + slip) if side == Side.BUY else ref * (1 - slip)
        cid = f"TB{uuid.uuid4().hex[:18].upper()}"  # Wallex allows only A-Z, 0-9 and _
        order = self.ex.place_limit_order(symbol, side, qty, limit, cid)
        deadline = time.time() + self.cfg.execution.fill_timeout_seconds
        while order.active and time.time() < deadline:
            time.sleep(2)
            order = self.ex.get_order(cid)
        if order.active:
            self.ex.cancel_order(cid)
            time.sleep(1)
            order = self.ex.get_order(cid)
        return order

    def _enter(self, symbol: str, size, book: OrderBook, strategy: str, decision_id: int, why: str):
        m = self.data_ex.market(symbol)
        fee_rate = self.ex.taker_fee_rate(symbol) or self.cfg.risk.fee_rate
        free = (self.ex.balances().get(self.quote) or type("B", (), {"free": 0.0})()).free
        ask = book.best_ask or size.notional / size.qty
        afford = round_down(free / (ask * (1 + fee_rate + self.cfg.risk.max_slippage_pct / 100)),
                            m.amount_precision)
        qty = min(size.qty, afford)
        if qty * ask < max(self.cfg.risk.min_order_quote, m.min_notional):
            self.journal.event("execution", f"{symbol}: only {free:,.0f} {self.quote} free after funding; "
                                            f"entry skipped", "warning")
            self.journal.x("UPDATE decisions SET outcome='not_filled' WHERE id=?", (decision_id,))
            return
        order = self._execute(symbol, Side.BUY, qty, book)
        if order.executed_qty <= 0:
            self.journal.event("execution", f"{symbol}: entry not filled ({order.status})", "warning")
            self.journal.x("UPDATE decisions SET outcome='not_filled' WHERE id=?", (decision_id,))
            return
        qty = order.executed_qty
        if self.live:  # the fee may be taken from the coin: trust the wallet, not the order
            b = self.ex.balances().get(m.base)
            if b:
                qty = min(qty, b.free)
        qty = round_down(qty, m.amount_precision)
        px = order.avg_price or size.notional / size.qty
        # Wallex's fee field may be denominated in the received asset; estimate in quote terms.
        fee_quote = order.executed_quote * (self.ex.taker_fee_rate(symbol) or self.cfg.risk.fee_rate)
        risk_per_unit = px - size.stop
        tp = px + self.cfg.risk.take_profit_r * risk_per_unit if self.cfg.risk.take_profit_r > 0 else None
        pos = Position(symbol=symbol, qty=qty, entry_price=px, stop=size.stop, take_profit=tp,
                       highest=px, opened_at=int(time.time()), strategy=strategy, entry_fee=fee_quote,
                       risk_per_unit=risk_per_unit, context_id=decision_id)
        self.journal.save_position(pos)
        self.journal.fill(symbol, "BUY", qty, px, fee_quote, order.client_id, "entry", why)
        self.journal.x("UPDATE decisions SET outcome='executed' WHERE id=?", (decision_id,))
        self.journal.event("trade", f"BUY {qty} {symbol} @ {px:,.2f} stop {size.stop:,.2f}"
                                    + (f" tp {tp:,.2f}" if tp else ""))

    def _exit(self, symbol: str, pos: Position, reason: str, book: OrderBook, qty: float | None = None):
        m = self.data_ex.market(symbol)
        b = self.ex.balances().get(m.base)
        qty = round_down(min(pos.qty if qty is None else qty, pos.qty, b.free if b else 0.0),
                         m.amount_precision)
        if qty <= 0:
            self.journal.event("execution", f"{symbol}: nothing to sell; dropping position", "warning")
            self.journal.drop_position(symbol)
            return
        order = self._execute(symbol, Side.SELL, qty, book)
        if order.executed_qty <= 0:
            self.journal.event("execution", f"{symbol}: exit ({reason}) not filled, will retry", "warning")
            return
        px = order.avg_price
        fee_quote = order.executed_quote * (self.ex.taker_fee_rate(symbol) or self.cfg.risk.fee_rate)
        tid = self.journal.close_trade(pos, px, fee_quote, order.executed_qty, reason)
        self.journal.fill(symbol, "SELL", order.executed_qty, px, fee_quote, order.client_id, "exit", reason)
        left = round_down(pos.qty - order.executed_qty, m.amount_precision)
        if left <= 0 or left * px < max(self.cfg.risk.min_order_quote, m.min_notional):
            self.journal.drop_position(symbol)
        else:
            pos.entry_fee *= left / pos.qty
            pos.qty = left
            self.journal.save_position(pos)
        self.journal.event("trade", f"SELL {order.executed_qty} {symbol} @ {px:,.2f} ({reason}) trade #{tid}")

    def flatten(self, symbol: str | None = None) -> None:
        for s, p in self.journal.positions().items():
            if symbol in (None, s):
                self._exit(s, p, "manual flatten", self.ex.orderbook(s))

    # ======================================================== housekeeping
    def housekeeping(self) -> None:
        L = self.cfg.learning
        if (self.signals or self.macro) and self._due("signals_poll", self.cfg.signals.poll_minutes * 60):
            if self.signals:
                self.signals.poll()
            if self.macro:
                self.macro.poll()
        if (self.signals or self.macro) and self._due("signals_eval", 3600):
            if self.signals:
                self.signals.evaluate()
            if self.macro:
                self.macro.evaluate()
                self.journal.set("macro_view", self.macro.view())
        if self._due("regime", 3600):
            self._update_regime()
        if self.nerkh and self.nerkh.enabled and self._due("nerkh_check", 300) and self.nerkh.due():
            self.nerkh.refresh()
        if L.enabled and L.post_mortem and self._due("post_mortem", 300):
            learning.write_post_mortems(self.journal, self.llm, L.max_lessons)
        if L.enabled and self._due("counterfactuals", 3600):
            learning.score_counterfactuals(self.data_ex, self.journal, self.cfg)
        if L.enabled and self._due("optimize_check", 600) and not (
                self._opt_thread and self._opt_thread.is_alive()):
            due = [s for s in self.cfg.symbols
                   if time.time() - self.journal.get(f"last_optimize:{s}", 0) >= L.optimize_every_hours * 3600]
            if due:
                # Runs for minutes: keep it off the loop that watches stops.
                self._opt_thread = threading.Thread(target=self._optimize_all, args=(due,),
                                                    daemon=True, name="optimizer")
                self._opt_thread.start()

    def _optimize_all(self, symbols: list[str]) -> None:
        for s in symbols:
            try:
                self.journal.event("learning", f"{s}: running walk-forward optimisation")
                learning.optimize(self.data_ex, self.journal, self.cfg, s)
            except Exception as e:
                log.exception("optimisation failed")
                self.journal.event("learning", f"{s}: optimisation failed: {e!r}", "error")

    def _update_regime(self) -> None:
        """Market-wide context: BTC/USDT daily trend + Toman/USDT move."""
        now = time.time()
        try:
            d = closed_only(self.data_ex.candles("BTCUSDT", "1d", int(now - 260 * 86400), int(now)), "1d", now)
        except ExchangeError:
            return
        if len(d) < 60:
            return
        cl = ind.closes(d)
        e50, e200 = ind.ema(cl, 50)[-1], ind.ema(cl, 200)[-1] if len(cl) >= 200 else None
        trend = "bull" if e50 and cl[-1] > e50 and (e200 is None or e50 > e200) else \
                "bear" if e50 and cl[-1] < e50 and (e200 is None or e50 < e200) else "chop"
        regime = {"btc_usdt_trend": trend, "btc_close": cl[-1], "btc_ema50": round(e50 or 0, 2),
                  "btc_ema200": round(e200, 2) if e200 else None, "ts": int(now)}
        regime.update(self._usdt_premium())
        self.journal.set("regime", regime)

    def _usdt_premium(self) -> dict:
        """Toman price of USDT on this venue vs Nobitex (largest Iranian exchange). A rich local
        premium means TMN prices are inflated relative to global ones."""
        try:
            local = self.data_ex.markets().get("USDTTMN")
            r = httpx.get("https://apiv2.nobitex.ir/market/stats",
                          params={"srcCurrency": "usdt", "dstCurrency": "rls"}, timeout=10,
                          headers={"User-Agent": "tradebot/0.1"}).json()
            nob = float(r["stats"]["usdt-rls"]["latest"]) / 10   # Nobitex REST is in Rial
            if local and nob:
                return {"usdt_tmn_here": local.last_price, "usdt_tmn_nobitex": nob,
                        "usdt_premium_vs_nobitex_pct": round((local.last_price / nob - 1) * 100, 3)}
        except Exception as e:
            log.info("usdt premium unavailable: %s", e)
        return {}
