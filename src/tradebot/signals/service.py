"""Ingest channel posts -> structured opinions -> score each channel by what actually happened.

Reliability uses a Beta(2,2) prior: a channel with 1 win out of 1 scores 0.6, not 1.0, so
channels have to earn trust with a track record.
"""
from __future__ import annotations

import json
import logging
import time

from ..exchange.base import Exchange
from ..journal import Journal
from ..llm import LLMError, MeteredLLM, parse_signals
from .sources import SignalSource, text_hash

log = logging.getLogger(__name__)

EVAL_HORIZON_H = 48      # score a call after this long if neither target nor stop was hit


class SignalService:
    def __init__(self, journal: Journal, sources: list[SignalSource], llm: MeteredLLM | None,
                 exchange: Exchange, quote: str, min_batch: int = 8, max_wait_minutes: float = 60):
        self.j = journal
        self.sources = sources
        self.min_batch = min_batch
        self.max_wait = max_wait_minutes * 60
        self.llm = llm
        self.ex = exchange
        self.quote = quote

    # ------------------------------------------------------------- ingest
    def poll(self) -> int:
        """Store new raw posts, then parse everything pending in batched Claude calls.
        If Claude is unavailable, posts stay pending and are retried next poll."""
        new = 0
        for src in self.sources:
            try:
                posts = src.fetch()
            except Exception as e:  # a broken source must not stop trading
                self.j.event("signals", f"{src.kind} fetch failed: {e}", "warning")
                continue
            for p in posts:
                h = text_hash(p.text)
                dup = self.j.rows("SELECT id FROM channel_signals WHERE channel=? AND text_hash=? AND ts>? LIMIT 1",
                                  (p.channel, h, p.ts - 2 * 86400))
                cur = self.j.x("""INSERT OR IGNORE INTO channel_signals(ts,source,channel,message_id,raw_text,
                                  is_signal,parsed,text_hash,summary) VALUES(?,?,?,?,?,0,?,?,?)""",
                               (p.ts, p.source, p.channel, p.message_id, p.text[:4000], int(bool(dup)), h,
                                f"duplicate of #{dup[0]['id']}" if dup else None))
                new += cur.rowcount
        if new:
            self.j.event("signals", f"queued {new} new channel posts")
        self.parse_pending()
        return new

    def parse_pending(self, limit: int = 45, force: bool = False) -> int:
        """Parse queued posts in one batched call, but only once ``min_batch`` posts are waiting
        or the oldest has waited ``max_wait`` - keeps Claude calls few without going stale."""
        if not self.llm:
            return 0
        rows = self.j.rows("SELECT id, channel, raw_text, ts FROM channel_signals WHERE parsed=0 "
                           "ORDER BY id LIMIT ?", (limit,))
        if not rows:
            return 0
        oldest_wait = time.time() - min(r["ts"] for r in rows)
        if not force and len(rows) < self.min_batch and oldest_wait < self.max_wait:
            return 0
        try:
            parsed = parse_signals(self.llm, [(r["channel"], r["raw_text"]) for r in rows])
        except (LLMError, ValueError) as e:
            self.j.event("signals", f"parsing {len(rows)} posts deferred: {e}", "warning")
            return 0
        for r, d in zip(rows, parsed):
            eval_sym, levels_ok, price = (self._pricing(d) if d.get("is_signal") else (None, False, None))
            self.j.x("""UPDATE channel_signals SET parsed=1, is_signal=?, symbol=?, direction=?, entry=?,
                        targets=?, stop=?, timeframe=?, confidence=?, summary=?, price_at_signal=?,
                        eval_symbol=?, levels_ok=? WHERE id=?""",
                     (int(bool(d.get("is_signal"))), (d.get("asset") or "").upper(),
                      d.get("direction", "neutral"), d.get("entry", 0), json.dumps(d.get("targets", [])),
                      d.get("stop", 0), d.get("timeframe", ""), d.get("confidence", 0),
                      d.get("summary", ""), price, eval_sym, int(levels_ok), r["id"]))
        self.j.event("signals", f"parsed {len(rows)} channel posts in "
                                f"{(len(rows) - 1) // 15 + 1} Claude call(s)")
        return len(rows)

    def _pricing(self, parsed: dict) -> tuple[str | None, bool, float | None]:
        """Pick the market to score a call on. Entry/target/stop levels are only usable when
        the call's quote currency matches that market (USDT targets can't be checked on TMN)."""
        asset = (parsed.get("asset") or "").upper()
        quote = (parsed.get("quote") or "").upper().replace("IRT", "")
        markets = self.ex.markets()
        levels = [x for x in [parsed.get("stop"), *(parsed.get("targets") or [])] if x]
        for q in [quote, "USDT", self.quote]:
            if q and f"{asset}{q}" in markets:
                m = markets[f"{asset}{q}"]
                ok = q == quote
                if not quote and levels and m.last_price:
                    # quote not stated (e.g. "$XRP LONG"): accept the levels if they sit near this
                    # market's price, i.e. they were clearly written in this currency
                    ok = all(0.7 < lv / m.last_price < 1.3 for lv in levels)
                return m.symbol, ok, m.last_price
        return None, False, None

    # ----------------------------------------------------------- scoring
    def evaluate(self, now: float | None = None) -> int:
        """Score pending calls: target hit first = win, stop first = loss, else sign of return."""
        now = now or time.time()
        done = 0
        pending = self.j.rows("""SELECT * FROM channel_signals WHERE is_signal=1 AND evaluated=0
                                 AND direction IN ('long','short') AND price_at_signal IS NOT NULL
                                 AND eval_symbol IS NOT NULL
                                 AND ts < ?""", (int(now - EVAL_HORIZON_H * 3600),))
        for s in pending:
            sym = s["eval_symbol"]
            if not sym:
                continue
            try:
                bars = self.ex.candles(sym, "1h", s["ts"], s["ts"] + EVAL_HORIZON_H * 3600)
            except Exception as e:
                log.warning("cannot score signal %s: %s", s["id"], e)
                continue
            outcome, ret = score_call(s, bars)
            self.j.x("UPDATE channel_signals SET evaluated=1, outcome=?, return_pct=? WHERE id=?",
                     (outcome, ret, s["id"]))
            done += 1
        return done

    # ----------------------------------------------------------- queries
    def reliability(self) -> dict[str, dict]:
        out = {}
        for r in self.j.rows("""SELECT channel, SUM(outcome='win') w, SUM(outcome='loss') l,
                                COUNT(*) n, AVG(return_pct) avg_ret FROM channel_signals
                                WHERE evaluated=1 GROUP BY channel"""):
            w, l = r["w"] or 0, r["l"] or 0
            out[r["channel"]] = {"reliability": round((w + 2) / (w + l + 4), 3), "wins": w,
                                 "losses": l, "scored": r["n"],
                                 "avg_return_pct": round(r["avg_ret"] or 0, 2)}
        return out

    def opinions_for(self, asset: str, max_age_hours: float) -> list[dict]:
        rel = self.reliability()
        rows = self.j.rows("""SELECT channel, ts, direction, entry, targets, stop, confidence, summary
                              FROM channel_signals WHERE is_signal=1 AND symbol=? AND ts>=?
                              ORDER BY ts DESC LIMIT 10""", (asset, int(time.time() - max_age_hours * 3600)))
        for r in rows:
            r["targets"] = json.loads(r["targets"] or "[]")
            r["age_hours"] = round((time.time() - r.pop("ts")) / 3600, 1)
            r["channel_track_record"] = rel.get(r["channel"], {"reliability": 0.5, "scored": 0})
        return rows


def score_call(s: dict, bars) -> tuple[str, float]:
    p0 = s["price_at_signal"]
    long = s["direction"] == "long"
    targets = json.loads(s["targets"] or "[]") if s.get("levels_ok") else []
    t1 = targets[0] if targets else 0
    stop = (s["stop"] or 0) if s.get("levels_ok") else 0
    for b in bars:
        if long:
            if stop and b.low <= stop:
                return "loss", round((stop / p0 - 1) * 100, 3)
            if t1 and b.high >= t1:
                return "win", round((t1 / p0 - 1) * 100, 3)
        else:
            if stop and b.high >= stop:
                return "loss", round((1 - stop / p0) * 100, 3)
            if t1 and b.low <= t1:
                return "win", round((1 - t1 / p0) * 100, 3)
    if not bars:
        return "unknown", 0.0
    ret = (bars[-1].close / p0 - 1) * 100 * (1 if long else -1)
    return ("win" if ret > 0.5 else "loss" if ret < -0.5 else "neutral"), round(ret, 3)
