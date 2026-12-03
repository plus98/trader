"""Event blocks: public warnings that say "do not buy this coin now" (and, for the serious ones,
"leave it if you hold it"). Block-only by design: a block can stop an entry or close a satellite
position, it can never open or enlarge one. The BTC/gold core is not affected.

Kinds
  monitoring   Binance "Monitoring" tag: the coin is at risk of being delisted        -> block + exit
  delisting    Binance announced it will delist the coin                              -> block + exit
  hack         exploit / hack news about the coin (added by hand or by a future feed) -> block + exit
  new_listing  Binance "newListing" tag: newly listed coins fade after the first days -> block
  unlock       a large token unlock is near (added by hand: no free calendar exists)  -> block
  manual       anything the owner wants kept out                                      -> block

Sources: Binance public product list and delisting notices (no account or key). The store is one
small SQLite file shared by every agent, because these events are global, not per exchange.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

EXIT_KINDS = ("delisting", "hack", "monitoring")          # strongest first
BLOCK_KINDS = EXIT_KINDS + ("new_listing", "unlock", "manual")
PRODUCTS = "https://www.binance.com/bapi/asset/v2/public/asset-service/product/get-products"
NOTICES = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
TAGS = {"Monitoring": "monitoring", "newListing": "new_listing"}
TAG_TTL = 3 * 86400            # a tag block lapses 3 days after the tag was last seen
DELIST_TTL = 45 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks (
  asset TEXT, kind TEXT, source TEXT, since INTEGER, until INTEGER, detail TEXT,
  PRIMARY KEY (asset, kind));
"""
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) tradebot/0.1", "Accept": "application/json",
            "clienttype": "web", "lang": "en"}
_DELIST = re.compile(r"^Binance Will Delist (.+?)(?: on |$)")


def delisted_assets(title: str) -> list[str]:
    """'Binance Will Delist ABC, DEF and GHI on 2026-11-20' -> ['ABC', 'DEF', 'GHI'].
    Pair removals, futures, margin and Alpha notices are not token delistings."""
    m = _DELIST.match(title.strip())
    if not m or re.search(r"Futures|Margin|Perpetual|Alpha|Pairs", title):
        return []
    return [t for t in re.split(r"[,\s]+|\band\b", m.group(1)) if re.fullmatch(r"[A-Z0-9]{2,12}", t)]


class EventBlocks:
    def __init__(self, path: Path | str, transport: httpx.BaseTransport | None = None):
        self.path, self.transport = str(path), transport
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    # ------------------------------------------------------------------ write
    def add(self, asset: str, kind: str, days: float, detail: str = "", source: str = "manual",
            now: float | None = None) -> None:
        if kind not in BLOCK_KINDS:
            raise ValueError(f"kind must be one of {BLOCK_KINDS}")
        now = int(now or time.time())
        with self._db() as db:
            db.execute("""INSERT INTO blocks(asset, kind, source, since, until, detail) VALUES(?,?,?,?,?,?)
                          ON CONFLICT(asset, kind) DO UPDATE SET until=excluded.until, detail=excluded.detail,
                          source=excluded.source""",
                       (asset.upper(), kind, source, now, int(now + days * 86400), detail))

    def remove(self, asset: str, kind: str | None = None) -> int:
        with self._db() as db:
            cur = db.execute("DELETE FROM blocks WHERE asset=? AND (? IS NULL OR kind=?)", (asset.upper(), kind, kind))
            return cur.rowcount

    def refresh(self, now: float | None = None) -> dict:
        """Pull Binance tags and delisting notices. Any failure leaves the existing blocks alone."""
        now = now or time.time()
        out = {"monitoring": 0, "new_listing": 0, "delisting": 0}
        with httpx.Client(timeout=20, transport=self.transport, headers=_HEADERS) as http:
            try:
                r = http.get(PRODUCTS, params={"includeEtf": "true"})
                r.raise_for_status()
                rows = r.json()["data"]
                seen: dict[tuple[str, str], None] = {}
                for x in rows:
                    for tag in x.get("tags") or []:
                        if tag in TAGS and x.get("b"):
                            seen[(x["b"].upper(), TAGS[tag])] = None
                for asset, kind in seen:
                    self.add(asset, kind, TAG_TTL / 86400, f"Binance {kind.replace('_', ' ')} tag", "binance", now)
                    out[kind] += 1
            except Exception as e:
                log.info("event blocks: Binance tags unavailable: %s", e)
            try:
                d = http.get(NOTICES, params={"type": 1, "catalogId": 161, "pageNo": 1, "pageSize": 20})
                d.raise_for_status()
                for c in d.json()["data"]["catalogs"]:
                    for a in c.get("articles", []):
                        released = int(a.get("releaseDate") or 0) / 1000
                        if now - released > DELIST_TTL:
                            continue
                        for asset in delisted_assets(a.get("title") or ""):
                            self.add(asset, "delisting", (released + DELIST_TTL - now) / 86400,
                                     (a.get("title") or "")[:120], "binance", now)
                            out["delisting"] += 1
            except Exception as e:
                log.info("event blocks: Binance notices unavailable: %s", e)
        return out

    # ------------------------------------------------------------------- read
    def active(self, now: float | None = None) -> list[dict]:
        now = int(now or time.time())
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM blocks WHERE until > ? ORDER BY asset, kind", (now,)).fetchall()]

    def check(self, asset: str, now: float | None = None) -> dict | None:
        """The most serious active block for this coin, with 'exit' = should a holder leave."""
        mine = [b for b in self.active(now) if b["asset"] == asset.upper()]
        if not mine:
            return None
        b = min(mine, key=lambda x: BLOCK_KINDS.index(x["kind"]))
        return {**b, "exit": b["kind"] in EXIT_KINDS}
