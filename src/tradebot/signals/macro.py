"""Macro news layer: Telegram news/commentary -> scored directional claims -> a rolling view.

Pipeline
  1. posts from ``role: macro`` sources are stored (reposts detected by text hash, never parsed twice)
  2. Claude extracts claims in batches: asset (USDT_TMN, GOLD_IR, ...), up/down, horizon, confidence
  3. each claim records the market price at the time of the post
  4. after its horizon, the claim is scored against what that market actually did
  5. the "macro view" weights live claims by confidence x recency x the channel's measured
     accuracy on that asset (Beta(2,2) prior, so unproven channels count ~half)

The view is context for Claude's entry reviews and the dashboard; it never trades by itself.
"""
from __future__ import annotations

import logging
import math
import time

from ..exchange.base import Exchange
from ..journal import Journal
from ..llm import LLMError, MeteredLLM, parse_macro
from .sources import SignalSource, text_hash

log = logging.getLogger(__name__)

# where each asset's claims are checked (Wallex markets); None = context only, not scored
ASSET_MARKET = {"USDT_TMN": "USDTTMN", "GOLD_IR": "XAUTTMN", "GOLD_OUNCE": "XAUTUSDT",
                "BTC": "BTCUSDT", "CRYPTO": "BTCUSDT", "OIL": None, "TSE": None}
# a move smaller than this (in %) counts as "flat", neither hit nor miss
FLAT_PCT = {"USDT_TMN": 0.3, "GOLD_IR": 0.5, "GOLD_OUNCE": 0.5, "BTC": 1.0, "CRYPTO": 1.0}
MAX_HORIZON_H = 168


class MacroService:
    def __init__(self, journal: Journal, sources: list[SignalSource], llm: MeteredLLM | None,
                 exchange: Exchange, min_batch: int = 10, max_wait_minutes: float = 120):
        self.j = journal
        self.sources = sources
        self.llm = llm
        self.ex = exchange
        self.min_batch = min_batch
        self.max_wait = max_wait_minutes * 60

    # ------------------------------------------------------------ ingest
    def poll(self, force: bool = False) -> int:
        new = 0
        for src in self.sources:
            try:
                posts = src.fetch()
            except Exception as e:
                self.j.event("macro", f"{src.kind} fetch failed: {e}", "warning")
                continue
            for p in posts:
                h = text_hash(p.text)
                dup = self.j.rows("SELECT id FROM macro_posts WHERE channel=? AND text_hash=? AND ts>? LIMIT 1",
                                  (p.channel, h, p.ts - 2 * 86400))
                cur = self.j.x("""INSERT OR IGNORE INTO macro_posts(ts,source,channel,message_id,raw_text,
                                  text_hash,parsed,relevant,summary) VALUES(?,?,?,?,?,?,?,?,?)""",
                               (p.ts, p.source, p.channel, p.message_id, p.text[:4000], h,
                                int(bool(dup)), 0 if dup else None,
                                f"duplicate of #{dup[0]['id']}" if dup else None))
                new += cur.rowcount
        self.parse_pending(force=force)
        return new

    def parse_pending(self, force: bool = False, limit: int = 45) -> int:
        if not self.llm:
            return 0
        rows = self.j.rows("SELECT id, ts, channel, raw_text FROM macro_posts WHERE parsed=0 ORDER BY id LIMIT ?",
                           (limit,))
        if not rows:
            return 0
        if not force and len(rows) < self.min_batch and time.time() - rows[0]["ts"] < self.max_wait:
            return 0
        try:
            parsed = parse_macro(self.llm, [(r["channel"], r["raw_text"]) for r in rows])
        except (LLMError, ValueError) as e:
            self.j.event("macro", f"parsing {len(rows)} posts deferred: {e}", "warning")
            return 0
        markets = self.ex.markets()
        n_claims = 0
        for r, d in zip(rows, parsed):
            self.j.x("UPDATE macro_posts SET parsed=1, relevant=?, event_type=?, summary=? WHERE id=?",
                     (int(bool(d.get("relevant"))), d.get("event_type"), d.get("summary"), r["id"]))
            if not d.get("relevant"):
                continue
            for c in d.get("claims", []):
                mk = ASSET_MARKET.get(c["asset"])
                price = markets[mk].last_price if mk and mk in markets else None
                horizon = min(max(float(c.get("horizon_hours") or 48), 4), MAX_HORIZON_H)
                self.j.x("""INSERT INTO macro_claims(post_id,ts,channel,asset,direction,horizon_h,confidence,
                            basis,market,price_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["ts"], r["channel"], c["asset"], c["direction"], horizon,
                          max(0.0, min(1.0, float(c.get("confidence") or 0))), c.get("basis"), mk, price))
                n_claims += 1
        self.j.event("macro", f"parsed {len(rows)} posts -> {n_claims} market claims")
        self.j.set("macro_view", self.view())
        return len(rows)

    # ----------------------------------------------------------- scoring
    def evaluate(self, now: float | None = None) -> int:
        now = now or time.time()
        done = 0
        due = self.j.rows("""SELECT * FROM macro_claims WHERE evaluated=0 AND market IS NOT NULL
                             AND price_at IS NOT NULL AND direction IN ('up','down')
                             AND ts + horizon_h*3600 <= ?""", (int(now),))
        for c in due:
            end = int(c["ts"] + c["horizon_h"] * 3600)
            try:
                bars = self.ex.candles(c["market"], "1h", end - 3 * 3600, end)
            except Exception as e:
                log.warning("macro claim %s not scored yet: %s", c["id"], e)
                continue
            if not bars:
                continue
            move = (bars[-1].close / c["price_at"] - 1) * 100
            flat = FLAT_PCT.get(c["asset"], 0.5)
            signed = move if c["direction"] == "up" else -move
            outcome = "hit" if signed > flat else "miss" if signed < -flat else "flat"
            self.j.x("UPDATE macro_claims SET evaluated=1, outcome=?, move_pct=? WHERE id=?",
                     (outcome, round(move, 3), c["id"]))
            done += 1
        # claims we can never score (no market) are closed out after their horizon
        self.j.x("""UPDATE macro_claims SET evaluated=1, outcome='unscored' WHERE evaluated=0
                    AND (market IS NULL OR price_at IS NULL OR direction='volatile')
                    AND ts + horizon_h*3600 <= ?""", (int(now),))
        if done:
            self.j.set("macro_view", self.view(now))
        return done

    def accuracy(self) -> dict[tuple[str, str], dict]:
        out = {}
        for r in self.j.rows("""SELECT channel, asset, SUM(outcome='hit') h, SUM(outcome='miss') m,
                                SUM(outcome='flat') f FROM macro_claims WHERE outcome IN ('hit','miss','flat')
                                GROUP BY channel, asset"""):
            h, m = r["h"] or 0, r["m"] or 0
            out[(r["channel"], r["asset"])] = {"hits": h, "misses": m, "flat": r["f"] or 0,
                                               "reliability": round((h + 2) / (h + m + 4), 3)}
        return out

    # -------------------------------------------------------------- view
    def view(self, now: float | None = None) -> dict:
        """Per asset: tilt in [-1, 1] (+ = expected up), weighted by confidence, recency and the
        channel's measured accuracy for that asset; plus the claims behind it."""
        now = now or time.time()
        acc = self.accuracy()
        live = self.j.rows("""SELECT c.*, p.summary FROM macro_claims c JOIN macro_posts p ON p.id=c.post_id
                              WHERE c.ts + c.horizon_h*3600 > ? AND c.direction IN ('up','down')
                              ORDER BY c.ts DESC""", (int(now),))
        assets: dict[str, dict] = {}
        for c in live:
            rel = acc.get((c["channel"], c["asset"]), {}).get("reliability", 0.5)
            age = max(0.0, now - c["ts"]) / 3600
            decay = math.exp(-age / max(c["horizon_h"], 1))
            w = c["confidence"] * decay * (rel / 0.5)          # unproven channel -> weight x1
            a = assets.setdefault(c["asset"], {"num": 0.0, "den": 0.0, "claims": []})
            a["num"] += w * (1 if c["direction"] == "up" else -1)
            a["den"] += w
            if len(a["claims"]) < 4:
                a["claims"].append({"channel": c["channel"], "direction": c["direction"],
                                    "summary": c["summary"], "confidence": c["confidence"],
                                    "age_hours": round(age, 1), "channel_reliability": rel})
        out = {}
        for k, a in assets.items():
            tilt = a["num"] / a["den"] if a["den"] else 0.0
            out[k] = {"tilt": round(tilt, 3), "weight": round(a["den"], 3),
                      "label": ("up" if tilt > 0.25 else "down" if tilt < -0.25 else "mixed"),
                      "claims": a["claims"]}
        return {"ts": int(now), "assets": out,
                "note": "tilt = confidence x recency x measured channel accuracy; context, not a signal"}

    def recent_posts(self, limit: int = 12) -> list[dict]:
        return self.j.rows("""SELECT id, ts, channel, event_type, summary FROM macro_posts
                              WHERE relevant=1 ORDER BY ts DESC LIMIT ?""", (limit,))
