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

import dataclasses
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
from .blocks import EventBlocks
from .derivlog import DerivLog
from .experiments import CrashRebound, GapRebound
from .marketdata import ContextFeeds, NerkhClient, shared_store
from .llm import LLMError, make_llm, review_trade
from .allocator import rebalance_orders, replay_state, sma, target_weights, trend_state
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
        self._stats: dict = {}
        self._check_units()
        recorded = self.journal.get("quote") or (self.journal.get("status") or {}).get("quote")
        if recorded and recorded != self.quote:
            raise ValueError(f"this journal holds {recorded} amounts but the config trades in {self.quote}. "
                             f"Stop the agent, back up {cfg.data_path}, then run `tradebot migrate-quote`.")
        self.journal.set("quote", self.quote)
        self.core_syms: list[str] = list(cfg.core.assets) if cfg.core.enabled else []
        for cs in self.core_syms:
            if cs not in markets or markets[cs].quote != self.quote:
                raise ValueError(f"core asset {cs} must be a {self.quote} market on {cfg.exchange.name}")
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
        self.context = ContextFeeds(self.shared, self.data_ex)
        self.experiments = [CrashRebound(self.journal, self.data_ex, cfg.experiments.crash_rebound),
                            GapRebound(self.journal, self.data_ex, cfg.experiments.gap_rebound)]
        self.derivlog = (DerivLog(cfg.derivlog.path, cfg.derivlog.max_symbols)
                         if cfg.derivlog.enabled and self.live else None)
        self.blocks = EventBlocks(cfg.events.path) if cfg.events.enabled else None
        self.kill_file = cfg.data_path / "KILL"
        self._timers: dict[str, float] = {}
        self._opt_thread: threading.Thread | None = None
        self._snaps: dict[str, dict] = {}        # latest indicator snapshot per symbol
        self._funding_books: dict[str, OrderBook] = {}
        self._candle_cache: dict[str, tuple[float, list]] = {}  # symbol -> (fetched_at, closed bars)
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
        active = [s for s in dict.fromkeys([*self.core_syms, *positions, *self.cfg.symbols, *self._universe])
                  if s in markets]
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
        btc = self._stats.get("BTCUSDT")
        self.journal.equity_point(equity, quote_total, account, usdt_tmn, self.quote,
                                  btc.last if btc and btc.last else None)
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
        if self.quote == "USDT" and not self.journal.get("bench_start") and btc and btc.last and equity > 0:
            self.journal.set("bench_start", {"ts": int(now), "equity_usdt": equity, "btc_usdt": btc.last})

        ctx = {"now": now, "equity": equity, "free_quote": bal[self.quote].free if self.quote in bal else 0.0,
               "drawdown": drawdown, "sod_equity": sod["equity"], "killed": killed, "balances": bal,
               "candidates": []}
        status_syms = {}
        for s in active:
            try:
                if s in self.core_syms:
                    status_syms[s] = self._process_core(s, books[s], ctx)
                else:
                    status_syms[s] = self._process_symbol(s, books[s], ctx)
            except ExchangeError as e:
                self.journal.event("exchange", f"{s}: {e}", "error")
                status_syms[s] = {"error": str(e)}
        if self.core_syms:
            try:
                self._core_step(ctx)
            except ExchangeError as e:
                self.journal.event("core", f"rebalance failed: {e}", "error")
                self.journal.set("core_pending", True)
        ctx.setdefault("core_reserve", float(self.journal.get("core_reserve", 0.0) or 0.0))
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
            "core": self.journal.get("core_status") if self.core_syms else None,
            "universe": {"tracked": len([k for k in self._stats if k.endswith(self.quote)]),
                         "eligible": len(self._universe), "core": list(self.cfg.symbols)},
        })

    def _rescan_universe(self, stats, markets) -> None:
        """Every market is tracked through the bulk call; only liquid ones are eligible to trade."""
        U = self.cfg.universe
        rows = []
        for sym, st in stats.items():
            m = markets.get(sym)
            if not m or m.quote != self.quote or m.base in U.exclude or sym in self.core_syms:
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

    def _price_in_quote(self, asset, books, markets, usdt_tmn) -> float:
        """Best available bid for ``asset`` in the quote currency, bridging through USDT/TMN for
        coins that only trade against the other one (dust, Toman itself)."""
        if asset == self.quote:
            return 1.0
        sym = f"{asset}{self.quote}"
        book = books.get(sym) or self._funding_books.get(sym)
        if book and book.best_bid:
            return book.best_bid
        st = self._stats.get(sym)
        if st and st.bid > 0:
            return st.bid
        if sym in markets and markets[sym].last_price:
            return markets[sym].last_price
        if usdt_tmn:
            if self.quote == "TMN" and f"{asset}USDT" in markets:
                return markets[f"{asset}USDT"].last_price * usdt_tmn
            if self.quote == "USDT":
                if asset == "TMN":
                    return 1 / usdt_tmn
                if f"{asset}TMN" in markets:
                    return markets[f"{asset}TMN"].last_price / usdt_tmn
        return 0.0

    def _account_value(self, bal, books, markets):
        """Value of EVERYTHING in the account (dust included) in the quote currency.
        Also returns the USDT/TMN rate so history can be shown in both currencies."""
        u = markets.get("USDTTMN")
        usdt_tmn = (self._stats["USDTTMN"].last if "USDTTMN" in self._stats and self._stats["USDTTMN"].last
                    else (u.last_price if u else None))
        total, rows = 0.0, []
        for asset, b in bal.items():
            if b.total <= 0:
                continue
            px = self._price_in_quote(asset, books, markets, usdt_tmn)
            total += b.total * px
            rows.append((asset, b.total, px, b.total * px))
        return total, rows, usdt_tmn

    def _min_order(self, symbol: str) -> float:
        """Smallest order we place on ``symbol``, in that market's quote currency: the exchange's
        own minimum and, for markets in our quote currency, the configured floor."""
        m = self.data_ex.market(symbol)
        st = self._stats.get(symbol)
        venue = max(m.min_notional or 0.0, st.min_notional if st else 0.0)
        return max(self.cfg.risk.min_order_quote, venue) if m.quote == self.quote else venue

    def _check_units(self) -> None:
        """Refuse to run a USDT account with Toman-sized settings (a 1000x mistake)."""
        if self.quote != "USDT":
            return
        bad = []
        if self.cfg.risk.min_order_quote > 100:
            bad.append(f"risk.min_order_quote={self.cfg.risk.min_order_quote}")
        if self.cfg.risk.max_order_quote > 1e6:
            bad.append(f"risk.max_order_quote={self.cfg.risk.max_order_quote}")
        if self.cfg.universe.min_volume_24h_quote > 1e8:
            bad.append(f"universe.min_volume_24h_quote={self.cfg.universe.min_volume_24h_quote}")
        if self.cfg.portfolio.min_volume_24h_quote > 1e8:
            bad.append(f"portfolio.min_volume_24h_quote={self.cfg.portfolio.min_volume_24h_quote}")
        if bad:
            raise ValueError("quote currency is USDT but these look like Toman amounts: " + ", ".join(bad))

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
    def _closed_candles(self, symbol: str, now: float, timeframe: str | None = None,
                        lookback: int | None = None) -> list:
        """Closed candles for the lookback window, re-downloaded only when a new bar should have
        closed (plus a safety refresh every 15 min). Keeps API load flat as symbols are added."""
        tf = timeframe or self.cfg.timeframe
        tf_sec = TIMEFRAMES[tf]
        lb = lookback or self.cfg.lookback_bars
        key = symbol if tf == self.cfg.timeframe else f"{symbol}|{tf}"
        cached = self._candle_cache.get(key)
        if cached:
            fetched_at, bars = cached
            next_close = (bars[-1].ts + 2 * tf_sec) if bars else 0
            if now < next_close + 20 and now - fetched_at < 900:
                return bars
        if cached and cached[1]:
            # incremental: only the bars since the last one we have (re-fetch that one too)
            old_bars = cached[1]
            fresh = self.ex.candles(symbol, tf, old_bars[-1].ts, int(now))
            merged = {b.ts: b for b in old_bars}
            merged.update({b.ts: b for b in fresh})
            bars = [merged[k] for k in sorted(merged)][-lb:]
        else:
            bars = self.ex.candles(symbol, tf, int(now - lb * tf_sec), int(now))
        bars = closed_only(bars, tf, now)
        self._candle_cache[key] = (now, bars)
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
        if (pos is None and new_bar and self.journal.get(f"last_bar:{symbol}") is None
                and now - (last.ts + tf_sec) > 7200):
            # first sight of this market (new symbol or after a cut-over): don't act on a bar
            # that closed hours ago, wait for the next one
            self.journal.set(f"last_bar:{symbol}", last.ts)
            st["note"] = "waiting for the next candle"
            return st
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
                else:
                    exit_reason = self._event_exit(symbol, m.base)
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
        floor = max(self.cfg.universe.min_volume_24h_quote, 1.0)
        return round(trend_score(snap) + 0.05 * sig.strength + 0.01 * math.log10(1 + vol / floor), 5)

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

    def _event_block(self, symbol: str, base: str, n_bars: int) -> str | None:
        """Block-only event filter. In log-only mode it records what it would have blocked."""
        E = self.cfg.events
        if not self.blocks:
            return None
        why = None
        b = self.blocks.check(base)
        if b:
            why = f"event block: {b['kind']} ({b['detail']})"
        elif E.min_history_bars and n_bars < E.min_history_bars:
            why = f"event block: only {n_bars} daily bars of history (newly listed)"
        if why and not E.enforce:
            self.journal.event("events", f"{symbol}: entry would be blocked - {why} [log-only]")
            return None
        return why

    def _event_exit(self, symbol: str, base: str) -> str | None:
        """Leave a satellite position when its coin gets a delisting / monitoring / hack block."""
        if not self.blocks:
            return None
        b = self.blocks.check(base)
        if not b or not b["exit"]:
            return None
        if not self.cfg.events.enforce:
            self.journal.event("events", f"{symbol}: position would be closed - {b['kind']} ({b['detail']}) [log-only]")
            return None
        return f"event: {b['kind']}"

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
        elif (self._satellite_count() >= self.cfg.risk.max_open_positions
              and not self.cfg.portfolio.rotation):
            block = f"{self.cfg.risk.max_open_positions} positions already open"
        else:
            block = self.risk.circuit_breaker(
                equity_start_of_day=ctx["sod_equity"],
                realized_today=self.journal.realized_since(utc_day_start(now)),
                trades_today=self.journal.entries_since(utc_day_start(now)),
                consecutive_losses=cons_losses)
        if not block:
            block = self._event_block(symbol, m.base, len(candles))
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
                                    fee_rate=fee_rate, min_notional=self._min_order(symbol), risk_mult=mult)
        if size.ok:  # now plan only what this size needs
            need = size.notional * (1 + fee_rate + self.cfg.risk.max_slippage_pct / 100)
            plan = self._funding_plan(symbol, snap, ctx, fee_rate, needed=need)
            if plan.available < need * 0.98:
                size = self.risk.size_entry(equity=ctx["equity"], free_quote=plan.available, price=entry_px,
                                            atr=atr_now, amount_precision=m.amount_precision,
                                            fee_rate=fee_rate, min_notional=self._min_order(symbol), risk_mult=mult)
        if not size.ok:
            self.journal.decision(symbol, strat.name, "BUY", sig.reason, "risk_blocked", size.reason)
            return
        if self._satellite_count() >= self.cfg.risk.max_open_positions and not any(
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
        if qty * bid < self._min_order(symbol):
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
                if s == symbol or s not in self._snaps or p.strategy == "core_trend":
                    continue
                m = self.data_ex.market(s)
                b = bal.get(m.base)
                bid = self._snaps[s].get("close")
                if b and bid:
                    rotation.append({"symbol": s, "base_free": min(b.free, p.qty), "bid": bid,
                                     "amount_precision": m.amount_precision,
                                     "score": trend_score(self._snaps[s])})
        # exposure cap: how much more may be invested in total
        sat = {s: p for s, p in self.journal.positions().items() if p.strategy != "core_trend"}
        invested = sum(p.qty * (self._snaps.get(s, {}).get("close") or p.entry_price) for s, p in sat.items())
        if self.core_syms:
            room = ctx["equity"] * self.cfg.core.satellite_max_pct / 100 - invested
        else:
            room = ctx["equity"] * P.max_capital_pct / 100 - invested
        free = max(0.0, ctx["free_quote"] - ctx.get("core_reserve", 0.0))
        if needed is None:
            needed = float("inf")
        plan = plan_funding(needed_quote=needed, free_quote=free, funding=funding,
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
            "external_context": self.context.latest(),
            "portfolio_role": ("satellite: a daily breakout sleeve capped at "
                               f"{self.cfg.core.satellite_max_pct:.0f}% of equity; a separate rule-based core "
                               "holds BTC/gold while their daily trend is up") if self.core_syms else "single strategy",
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
        base = self.data_ex.market(symbol).base
        before = self._wallet_total(base) if self.live else None
        order = self.ex.place_limit_order(symbol, side, qty, limit, cid)
        deadline = time.time() + self.cfg.execution.fill_timeout_seconds
        while order.active and time.time() < deadline:
            time.sleep(2)
            order = self._order_state(cid) or order
        if order.active:
            self.ex.cancel_order(cid)
            time.sleep(1)
            for attempt in range(4):
                fresh = self._order_state(cid)
                if fresh is not None:
                    return fresh
                if attempt < 3:
                    time.sleep(3)
            order = self._order_from_wallet(order, side, ref, base, before)
        return order

    def _order_state(self, cid: str):
        """The order as the exchange reports it, or None if the lookup failed. A placed order
        must never be lost because one status call failed (Nobitex answered 404 for an order
        that had just filled, 2026-12-04)."""
        try:
            return self.ex.get_order(cid)
        except ExchangeError as e:
            log.warning("order %s: status lookup failed: %s", cid, e)
            return None

    def _wallet_total(self, asset: str) -> float | None:
        try:
            b = self.ex.balances().get(asset)
            return b.total if b else 0.0
        except ExchangeError:
            return None

    def _order_from_wallet(self, order, side: Side, ref: float, base: str, before: float | None):
        """Last resort when the exchange will not tell us what happened to an order: read the
        fill from the change in the wallet, so the position is tracked and gets its stop."""
        after = self._wallet_total(base) if before is not None else None
        if after is None:
            self.journal.event("execution", f"{order.symbol}: order {order.client_id} was placed but its result "
                                            f"cannot be read; check the wallet for an untracked holding", "error")
            raise ExchangeError(f"{order.symbol}: order {order.client_id} placed, result unknown")
        moved = (after - before) if side == Side.BUY else (before - after)
        done = min(max(moved, 0.0), order.quantity)
        if done < order.quantity * 1e-6:
            done = 0.0
        self.journal.event("execution", f"{order.symbol}: order status unavailable; fill of {done:g} {base} read from "
                                        f"the wallet (price estimated at {ref:,.6g})", "warning")
        return dataclasses.replace(order, executed_qty=done, executed_quote=done * ref, active=False,
                                   status="FROM_WALLET")

    def _enter(self, symbol: str, size, book: OrderBook, strategy: str, decision_id: int, why: str):
        m = self.data_ex.market(symbol)
        fee_rate = self.ex.taker_fee_rate(symbol) or self.cfg.risk.fee_rate
        free = (self.ex.balances().get(self.quote) or type("B", (), {"free": 0.0})()).free
        ask = book.best_ask or size.notional / size.qty
        afford = round_down(free / (ask * (1 + fee_rate + self.cfg.risk.max_slippage_pct / 100)),
                            m.amount_precision)
        qty = min(size.qty, afford)
        if qty * ask < self._min_order(symbol):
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

    def _exit(self, symbol: str, pos: Position, reason: str, book: OrderBook, qty: float | None = None,
              kind: str = "exit"):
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
        if pos.strategy == "core_trend":   # rule-based: no Claude post-mortem, no streak counting
            self.journal.x("UPDATE closed_trades SET lesson_done=1 WHERE id=?", (tid,))
        self.journal.fill(symbol, "SELL", order.executed_qty, px, fee_quote, order.client_id, kind, reason)
        left = round_down(pos.qty - order.executed_qty, m.amount_precision)
        if left <= 0 or left * px < self._min_order(symbol):
            self.journal.drop_position(symbol)
        else:
            pos.entry_fee *= left / pos.qty
            pos.qty = left
            self.journal.save_position(pos)
        self.journal.event("trade", f"SELL {order.executed_qty} {symbol} @ {px:,.2f} ({reason}) trade #{tid}")

    def _satellite_count(self) -> int:
        return sum(1 for p in self.journal.positions().values() if p.strategy != "core_trend")

    # ================================================================= core
    def _process_core(self, symbol: str, book: OrderBook, ctx: dict) -> dict:
        """Every tick: backstop stop. On each new daily close: update the trend state."""
        C = self.cfg.core
        now = ctx["now"]
        bars = self._closed_candles(symbol, now, timeframe="1d", lookback=C.sma + 60)
        st = {"price": book.mid, "bid": book.best_bid, "ask": book.best_ask,
              "spread_pct": round(book.spread_pct or 0, 3), "strategy": "core_trend", "bars": len(bars)}
        if len(bars) < C.sma:
            st["note"] = f"core: needs {C.sma} daily candles, has {len(bars)}"
            ctx.setdefault("core_info", {})[symbol] = {"state": None, "stale": True, "book": book}
            return st
        closes = [b.close for b in bars]
        last = bars[-1]
        stale = now - (last.ts + 86400) > 1.5 * 86400
        band = C.band_pct / 100
        prev = self.journal.get(f"core_state:{symbol}")
        if self.journal.get(f"core_bar:{symbol}") != last.ts:
            state = replay_state(closes, C.sma, band) if prev is None else trend_state(closes, C.sma, band, prev)
            if self.journal.get(f"core_lockout:{symbol}") and state is False:
                self.journal.x("DELETE FROM kv WHERE key=?", (f"core_lockout:{symbol}",))
                self.journal.event("core", f"{symbol}: trend turned off after the backstop stop; re-entry allowed again")
            if state != prev:
                self.journal.event("core", f"{symbol}: trend {'ON' if state else 'OFF'} (close {closes[-1]:,.2f} vs "
                                           f"{C.sma}-day average {sma(closes, C.sma):,.2f})")
            self.journal.set(f"core_state:{symbol}", state)
            self.journal.set(f"core_bar:{symbol}", last.ts)
            ctx["core_due"] = True
        else:
            state = prev
        pos = self.journal.positions().get(symbol)
        if pos and pos.strategy == "core_trend" and book.best_bid and book.best_bid <= pos.stop:
            self._exit(symbol, pos, "core backstop stop", self.ex.orderbook(symbol), kind="core")
            self.journal.set(f"core_lockout:{symbol}", True)
            self.journal.event("core", f"{symbol}: backstop stop hit; no re-entry until the trend resets", "warning")
            pos = self.journal.positions().get(symbol)
        avg = sma(closes, C.sma)
        ctx.setdefault("core_info", {})[symbol] = {"state": state, "stale": stale, "book": book}
        st.update({"last_bar": last.ts, "stale": stale, "position": pos.__dict__ if pos else None,
                   "trend_score": round(closes[-1] / avg - 1, 5),
                   "core": {"state": state, "sma": avg, "close": closes[-1], "target_weight": C.assets[symbol],
                            "distance_pct": round((closes[-1] / avg - 1) * 100, 2),
                            "on_above": avg * (1 + band), "off_below": avg * (1 - band),
                            "locked": bool(self.journal.get(f"core_lockout:{symbol}"))}})
        return st

    def _core_values(self, info: dict) -> dict[str, float]:
        out = {}
        for sym, p in self.journal.positions().items():
            if sym in info and p.strategy == "core_trend" and info[sym]["book"].best_bid:
                out[sym] = p.qty * info[sym]["book"].best_bid
        return out

    def _core_step(self, ctx: dict) -> None:
        """Rebalance the core after a new daily close (or retry an unfinished rebalance)."""
        C = self.cfg.core
        info = ctx.get("core_info", {})
        now = ctx["now"]
        pending = bool(self.journal.get("core_pending", False))
        if not (ctx.get("core_due") or (pending and self._due("core_retry", 300))):
            return
        if ctx["killed"]:
            self.journal.event("core", "kill switch is on: core rebalance postponed", "warning")
            self.journal.set("core_pending", True)
            return
        if set(info) != set(self.core_syms) or any(i["stale"] or i["state"] is None for i in info.values()):
            self.journal.event("core", "daily data missing or stale: core rebalance postponed", "warning")
            self.journal.set("core_pending", True)
            return
        equity = ctx["equity"]
        bal = ctx["balances"]
        positions = self.journal.positions()
        for sym in self.core_syms:    # coins already held (e.g. bought before the core existed)
            m = self.data_ex.market(sym)
            b, bid = bal.get(m.base), info[sym]["book"].best_bid
            if sym not in positions and b and bid and b.free * bid >= self._min_order(sym):
                qty = round_down(b.free, m.amount_precision)
                self.journal.save_position(Position(
                    symbol=sym, qty=qty, entry_price=bid, stop=bid * (1 - C.catastrophic_stop_pct / 100),
                    take_profit=None, highest=bid, opened_at=int(now), strategy="core_trend",
                    risk_per_unit=bid * C.catastrophic_stop_pct / 100))
                self.journal.event("core", f"{sym}: existing {qty} {m.base} now managed by the core")
        current = self._core_values(info)
        states = {s: bool(info[s]["state"]) and not self.journal.get(f"core_lockout:{s}") for s in self.core_syms}
        targets = target_weights(states, C.assets)
        orders = rebalance_orders(current, targets, equity, C.drift_pct / 100,
                                  {s: self._min_order(s) for s in self.core_syms}, universe=self.core_syms)
        status = {"ts": int(now), "states": states, "targets": targets, "equity": equity,
                  "current_values": current, "orders": [o.__dict__ for o in orders], "dry_run": C.dry_run}
        if orders and C.dry_run:
            self.journal.event("core", "DRY RUN - would " + "; ".join(
                f"{o.side} {o.value:,.2f} {self.quote} of {o.symbol} ({o.reason})" for o in orders))
            orders = []
        ok = True
        for o in orders:
            try:
                ok = self._core_order(o, ctx) and ok
            except ExchangeError as e:
                self.journal.event("core", f"{o.side} {o.symbol} failed: {e}", "error")
                ok = False
        self.journal.set("core_pending", not ok)
        after = self._core_values(info)
        reserve = sum(max(0.0, w * equity - after.get(s, 0.0)) for s, w in targets.items())
        ctx["core_reserve"] = reserve
        self.journal.set("core_reserve", reserve)
        status.update({"values_after": after, "reserve": reserve, "pending": not ok})
        self.journal.set("core_status", status)

    def _core_order(self, o, ctx) -> bool:
        C = self.cfg.core
        sym = o.symbol
        m = self.data_ex.market(sym)
        book = self.ex.orderbook(sym)
        if (book.spread_pct or 99) > C.max_spread_pct:
            self.journal.event("core", f"{sym}: spread {book.spread_pct or 0:.2f}% too wide, {o.side} postponed", "warning")
            return False
        if o.side == "SELL":
            pos = self.journal.positions().get(sym)
            if not pos:
                return True
            full = o.reason == "trend off"
            qty = pos.qty if full else min(pos.qty, o.value / book.best_bid)
            self._exit(sym, pos, f"core: {o.reason}", book, qty=qty, kind="core")
            return (sym not in self.journal.positions()) if full else True
        fee = self.ex.taker_fee_rate(sym) or self.cfg.risk.fee_rate
        slip = self.cfg.risk.max_slippage_pct / 100
        b = self.ex.balances().get(self.quote)
        free = b.free if b else 0.0
        ask = book.best_ask
        value = min(o.value, free / (1 + fee + slip))
        qty = round_down(value / ask, m.amount_precision)
        if qty * ask < self._min_order(sym):
            self.journal.event("core", f"{sym}: only {free:,.2f} {self.quote} free, buy postponed", "warning")
            return False
        _, est_slip, filled = estimate_fill(book, Side.BUY, qty)
        if filled < 0.999 or est_slip > self.cfg.risk.max_slippage_pct:
            self.journal.event("core", f"{sym}: book too thin (slippage {est_slip:.2f}%), buy postponed", "warning")
            return False
        old = self.journal.positions().get(sym)
        order = self._execute(sym, Side.BUY, qty, book)
        if order.executed_qty <= 0:
            self.journal.event("core", f"{sym}: buy not filled ({order.status})", "warning")
            return False
        got = order.executed_qty
        if self.live:   # the fee may be taken in the coin: trust the wallet
            wb = self.ex.balances().get(m.base)
            if wb:
                got = min(got, max(0.0, wb.free - (old.qty if old else 0.0)))
        got = round_down(got, m.amount_precision)
        px = order.avg_price
        fee_q = order.executed_quote * fee
        if old:
            qty_n = old.qty + got
            entry = (old.qty * old.entry_price + got * px) / qty_n
            old.qty, old.entry_price, old.entry_fee = qty_n, entry, old.entry_fee + fee_q
            old.stop = entry * (1 - C.catastrophic_stop_pct / 100)
            old.risk_per_unit = entry - old.stop
            old.highest = max(old.highest, px)
            self.journal.save_position(old)
        else:
            stop = px * (1 - C.catastrophic_stop_pct / 100)
            self.journal.save_position(Position(
                symbol=sym, qty=got, entry_price=px, stop=stop, take_profit=None, highest=px,
                opened_at=int(time.time()), strategy="core_trend", entry_fee=fee_q, risk_per_unit=px - stop))
        self.journal.fill(sym, "BUY", got, px, fee_q, order.client_id, "core", o.reason)
        self.journal.event("trade", f"core BUY {got} {sym} @ {px:,.2f} ({o.reason})")
        return got >= qty * 0.98

    # ================================================================ sweep
    def _sweep_toman(self) -> None:
        """Convert idle Toman to USDT. Central-bank halts, caps and price bands are normal here:
        any failure backs off (1 h doubling to 12 h) and is retried later."""
        S = self.cfg.sweep
        now = time.time()
        if now < float(self.journal.get("sweep_backoff_until", 0) or 0):
            return
        bal = self.ex.balances().get("TMN")
        free = bal.free if bal else 0.0
        if free < S.min_order_tmn:
            return
        day = utc_day_start(now)
        done = self.journal.rows("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE kind='sweep' AND ts>=?", (day,))[0]["q"]
        room = S.max_usdt_per_day - done
        if room <= 1:
            return

        def backoff(msg: str):
            n = int(self.journal.get("sweep_failures", 0) or 0) + 1
            wait = min(3600 * 2 ** (n - 1), 12 * 3600)
            self.journal.set("sweep_failures", n)
            self.journal.set("sweep_backoff_until", now + wait)
            self.journal.event("sweep", f"Toman -> USDT not possible now ({msg}); retry in {wait / 3600:.0f} h")
        try:
            book = self.ex.orderbook("USDTTMN")
            ask = book.best_ask
            if not ask:
                return backoff("no USDT/TMN offers")
            usd = ((self.shared.get("nerkh_latest") or {}).get("prices") or {}).get("USD", {}).get("price")
            if usd and ask > usd * (1 + S.max_premium_pct / 100):
                return backoff(f"USDT at {ask:,.0f} is more than {S.max_premium_pct}% above the dollar ({usd:,.0f})")
            fee = self.ex.taker_fee_rate("USDTTMN") or self.cfg.risk.fee_rate
            m = self.data_ex.market("USDTTMN")
            qty = round_down(min(free / (ask * (1 + self.cfg.risk.max_slippage_pct / 100) * (1 + fee)), room),
                             m.amount_precision)
            if qty * ask < max(S.min_order_tmn, self._min_order("USDTTMN")):
                return
            order = self._execute("USDTTMN", Side.BUY, qty, book)
        except ExchangeError as e:
            return backoff(str(e)[:120])
        if order.executed_qty <= 0:
            return backoff(f"order not filled ({order.status})")
        self.journal.fill("USDTTMN", "BUY", order.executed_qty, order.avg_price,
                          order.executed_quote * fee, order.client_id, "sweep", "idle Toman to USDT")
        self.journal.set("sweep_failures", 0)
        self.journal.event("sweep", f"converted {order.executed_quote:,.0f} Toman to {order.executed_qty} USDT "
                                    f"@ {order.avg_price:,.0f}")

    def flatten(self, symbol: str | None = None) -> None:
        for s, p in self.journal.positions().items():
            if symbol in (None, s):
                self._exit(s, p, "manual flatten", self.ex.orderbook(s))

    # ======================================================== housekeeping
    def housekeeping(self) -> None:
        L = self.cfg.learning
        if (self.cfg.sweep.enabled and self.quote == "USDT" and not self.kill_file.exists()
                and self._due("sweep", self.cfg.sweep.every_minutes * 60)):
            self._sweep_toman()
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
        if self._due("context_feeds", 3600):
            self.context.refresh()
        score = self._due("experiment_score", 3600)
        for x in self.experiments:             # paper-only experiments: never place orders
            try:
                x.step(getattr(self, "_stats", {}))
                if score:
                    self.journal.set(f"experiment_{x.name}", x.scoreboard())
            except Exception as e:
                log.info("%s experiment failed: %s", x.name, e)
        if self.derivlog:                      # recorder only; runs in its own thread
            self.derivlog.step({s[:-4] for s in getattr(self, "_stats", {}) if s.endswith("USDT")})
        if self.blocks and self._due("event_blocks", self.cfg.events.refresh_hours * 3600):
            try:
                n = self.blocks.refresh()
                log.info("event blocks refreshed: %s", n)
            except Exception as e:
                log.info("event blocks refresh failed: %s", e)
        if self.nerkh and self.nerkh.enabled and self._due("nerkh_check", 300) and self.nerkh.due():
            self.nerkh.refresh()
        if L.enabled and L.post_mortem and self._due("post_mortem", 300):
            learning.write_post_mortems(self.journal, self.llm, L.max_lessons)
        if L.enabled and self._due("counterfactuals", 3600):
            learning.score_counterfactuals(self.data_ex, self.journal, self.cfg,
                                           horizon_bars=self.cfg.learning.cf_horizon_bars)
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
        regime.update(self._alt_breadth())
        self.journal.set("regime", regime)

    def _alt_breadth(self) -> dict:
        """Share of the coins we follow that trade above their 50-day average. Measurement only:
        it is saved with every entry decision so its value as a filter can be judged later."""
        above = n = 0
        for key, (_, bars) in list(self._candle_cache.items()):
            if "|" in key or key in self.core_syms or len(bars) < 50 or self.cfg.timeframe != "1d":
                continue
            n += 1
            above += bars[-1].close > sum(b.close for b in bars[-50:]) / 50
        return {"alt_breadth_50d_pct": round(above / n * 100, 1), "alt_breadth_coins": n} if n >= 5 else {}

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
