"""SQLite journal: the bot's memory. Everything the dashboard shows comes from here."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path

from .models import Position

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS positions (symbol TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, side TEXT, qty REAL, price REAL,
  fee REAL, client_id TEXT, kind TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS closed_trades (
  id INTEGER PRIMARY KEY, symbol TEXT, strategy TEXT, opened_at INTEGER, closed_at INTEGER,
  qty REAL, entry REAL, exit REAL, pnl REAL, r_multiple REAL, exit_reason TEXT,
  context_id INTEGER, lesson_done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, strategy TEXT, action TEXT, reason TEXT,
  outcome TEXT, detail TEXT, review TEXT, context TEXT,
  cf_done INTEGER DEFAULT 0, cf_r REAL, cf_exit TEXT);
CREATE TABLE IF NOT EXISTS equity (ts INTEGER PRIMARY KEY, equity REAL, quote REAL,
  account REAL, usdt_tmn REAL);
CREATE TABLE IF NOT EXISTS holdings (ts INTEGER, asset TEXT, qty REAL, price REAL, value REAL,
  PRIMARY KEY (ts, asset));
CREATE TABLE IF NOT EXISTS api_calls (id INTEGER PRIMARY KEY, ts INTEGER, provider TEXT, ok INTEGER, status INTEGER);
CREATE TABLE IF NOT EXISTS fx_rates (ts INTEGER, source TEXT, symbol TEXT, grp TEXT, price REAL,
  change_24h_pct REAL, src_update TEXT);
CREATE INDEX IF NOT EXISTS fx_rates_sym ON fx_rates(symbol, ts);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts INTEGER, level TEXT, kind TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY, ts INTEGER, trade_id INTEGER, text TEXT, tags TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS channel_signals (
  id INTEGER PRIMARY KEY, ts INTEGER, source TEXT, channel TEXT, message_id TEXT, raw_text TEXT,
  is_signal INTEGER, symbol TEXT, direction TEXT, entry REAL, targets TEXT, stop REAL,
  timeframe TEXT, confidence REAL, summary TEXT,
  price_at_signal REAL, eval_symbol TEXT, levels_ok INTEGER DEFAULT 0, parsed INTEGER DEFAULT 1,
  evaluated INTEGER DEFAULT 0, outcome TEXT, return_pct REAL,
  UNIQUE(source, channel, message_id));
CREATE TABLE IF NOT EXISTS macro_posts (
  id INTEGER PRIMARY KEY, ts INTEGER, source TEXT, channel TEXT, message_id TEXT, raw_text TEXT,
  text_hash TEXT, parsed INTEGER DEFAULT 0, relevant INTEGER, event_type TEXT, summary TEXT,
  UNIQUE(source, channel, message_id));
CREATE TABLE IF NOT EXISTS macro_claims (
  id INTEGER PRIMARY KEY, post_id INTEGER, ts INTEGER, channel TEXT, asset TEXT, direction TEXT,
  horizon_h REAL, confidence REAL, basis TEXT, market TEXT, price_at REAL,
  evaluated INTEGER DEFAULT 0, outcome TEXT, move_pct REAL);
CREATE TABLE IF NOT EXISTS optimizations (
  id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, strategy TEXT, old_params TEXT,
  new_params TEXT, old_score REAL, new_score REAL, adopted INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY, ts INTEGER, purpose TEXT, backend TEXT, model TEXT, ok INTEGER,
  duration_ms INTEGER, input_tokens INTEGER, output_tokens INTEGER, api_equivalent_usd REAL, error TEXT);
CREATE TABLE IF NOT EXISTS active_params (symbol TEXT PRIMARY KEY, strategy TEXT, params TEXT, since INTEGER);
"""


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a journal was first created."""
        added = {"channel_signals": [("parsed", "INTEGER DEFAULT 1"), ("text_hash", "TEXT")],
                 "equity": [("account", "REAL"), ("usdt_tmn", "REAL"), ("unit", "TEXT"), ("btc_usdt", "REAL")],
                 "decisions": [("cf_done", "INTEGER DEFAULT 0"), ("cf_r", "REAL"), ("cf_exit", "TEXT"),
                               ("cf_checked", "INTEGER")]}
        for table, cols in added.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    # ----------------------------------------------------------------- core
    def x(self, sql: str, args=()) -> sqlite3.Cursor:
        with self._lock:
            return self.db.execute(sql, args)

    def rows(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def get(self, key: str, default=None):
        r = self.rows("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(r[0]["value"]) if r else default

    def set(self, key: str, value) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))

    def event(self, kind: str, message: str, level: str = "info") -> None:
        self.x("INSERT INTO events(ts,level,kind,message) VALUES(?,?,?,?)",
               (int(time.time()), level, kind, message))

    # ------------------------------------------------------------ positions
    def positions(self) -> dict[str, Position]:
        known = set(Position.__dataclass_fields__)
        return {r["symbol"]: Position(**{k: v for k, v in json.loads(r["data"]).items() if k in known})
                for r in self.rows("SELECT * FROM positions")}

    def save_position(self, p: Position) -> None:
        self.x("INSERT INTO positions(symbol,data) VALUES(?,?) ON CONFLICT(symbol) DO UPDATE SET data=excluded.data",
               (p.symbol, json.dumps(asdict(p))))

    def drop_position(self, symbol: str) -> None:
        self.x("DELETE FROM positions WHERE symbol=?", (symbol,))

    # --------------------------------------------------------------- trades
    def fill(self, symbol, side, qty, price, fee, client_id, kind, reason) -> None:
        self.x("INSERT INTO fills(ts,symbol,side,qty,price,fee,client_id,kind,reason) VALUES(?,?,?,?,?,?,?,?,?)",
               (int(time.time()), symbol, side, qty, price, fee, client_id, kind, reason))

    def close_trade(self, p: Position, exit_price: float, exit_fee: float, qty: float,
                    reason: str) -> int:
        pnl = qty * exit_price - exit_fee - qty * p.entry_price - p.entry_fee * (qty / p.qty if p.qty else 1)
        r = pnl / (p.risk_per_unit * qty) if p.risk_per_unit and qty else 0.0
        cur = self.x("""INSERT INTO closed_trades(symbol,strategy,opened_at,closed_at,qty,entry,exit,pnl,
                        r_multiple,exit_reason,context_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     (p.symbol, p.strategy, p.opened_at, int(time.time()), qty, p.entry_price,
                      exit_price, pnl, r, reason, p.context_id))
        return cur.lastrowid

    def realized_since(self, ts: int) -> float:
        r = self.rows("SELECT COALESCE(SUM(pnl),0) s FROM closed_trades WHERE closed_at>=?", (ts,))
        return float(r[0]["s"])

    def entries_since(self, ts: int) -> int:
        return self.rows("SELECT COUNT(*) n FROM fills WHERE kind='entry' AND ts>=?", (ts,))[0]["n"]

    def consecutive_losses(self) -> int:
        reset = self.get("loss_streak_reset_at", 0)
        n = 0
        for r in self.rows("SELECT pnl FROM closed_trades WHERE closed_at>=? AND strategy != 'core_trend' "
                           "ORDER BY closed_at DESC", (reset,)):
            if r["pnl"] > 0:
                break
            n += 1
        return n

    # ------------------------------------------------------------ decisions
    def decision(self, symbol, strategy, action, reason, outcome, detail="", review=None,
                 context=None) -> int:
        cur = self.x("""INSERT INTO decisions(ts,symbol,strategy,action,reason,outcome,detail,review,context)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                     (int(time.time()), symbol, strategy, action, reason, outcome, detail,
                      json.dumps(review) if review is not None else None,
                      json.dumps(context) if context is not None else None))
        return cur.lastrowid

    def equity_point(self, equity: float, quote: float, account: float | None = None,
                     usdt_tmn: float | None = None, unit: str | None = None,
                     btc_usdt: float | None = None) -> None:
        """``unit`` is the currency the amounts are in (NULL on old rows = Toman)."""
        self.x("INSERT OR REPLACE INTO equity(ts,equity,quote,account,usdt_tmn,unit,btc_usdt) VALUES(?,?,?,?,?,?,?)",
               (int(time.time()), equity, quote, account, usdt_tmn, unit, btc_usdt))

    def holdings_snapshot(self, rows: list[tuple[str, float, float, float]]) -> None:
        ts = int(time.time())
        for asset, qty, price, value in rows:
            self.x("INSERT OR REPLACE INTO holdings(ts,asset,qty,price,value) VALUES(?,?,?,?,?)",
                   (ts, asset, qty, price, value))

    # -------------------------------------------------------------- lessons
    def active_lessons(self, limit: int = 25) -> list[dict]:
        return self.rows("SELECT * FROM lessons WHERE active=1 ORDER BY id DESC LIMIT ?", (limit,))

    def add_lesson(self, trade_id: int | None, text: str, tags: list[str], max_lessons: int) -> None:
        self.x("INSERT INTO lessons(ts,trade_id,text,tags) VALUES(?,?,?,?)",
               (int(time.time()), trade_id, text, json.dumps(tags)))
        # keep the lesson set bounded so the review prompt stays focused
        self.x("""UPDATE lessons SET active=0 WHERE active=1 AND id NOT IN
                  (SELECT id FROM lessons WHERE active=1 ORDER BY id DESC LIMIT ?)""", (max_lessons,))

    # ----------------------------------------------------------- parameters
    def active_params(self, symbol: str) -> dict | None:
        r = self.rows("SELECT * FROM active_params WHERE symbol=?", (symbol,))
        if not r:
            return None
        return {"strategy": r[0]["strategy"], "params": json.loads(r[0]["params"]), "since": r[0]["since"]}

    def set_active_params(self, symbol: str, strategy: str, params: dict) -> None:
        self.x("""INSERT INTO active_params(symbol,strategy,params,since) VALUES(?,?,?,?)
                  ON CONFLICT(symbol) DO UPDATE SET strategy=excluded.strategy, params=excluded.params,
                  since=excluded.since""", (symbol, strategy, json.dumps(params), int(time.time())))

    # ------------------------------------------------------------ migration
    def migrate_quote(self, new_quote: str, dry_run: bool = True) -> list[str]:
        """Switch a journal to another account currency (e.g. Toman -> USDT). History is kept;
        rows are tagged by unit so charts stay continuous. Run with the agent stopped."""
        old = self.get("quote") or (self.get("status") or {}).get("quote") or "TMN"
        if old == new_quote:
            return [f"journal already in {new_quote}: nothing to do"]
        actions = []
        for sym, p in self.positions().items():
            if not sym.endswith(new_quote):
                actions.append(f"drop position {sym} ({p.qty} @ {p.entry_price:,.2f}, {p.strategy}); "
                               f"the coins stay in the account and the new setup takes them over")
        peak = None
        for r in self.rows("SELECT COALESCE(account, equity) v, usdt_tmn, unit FROM equity"):
            unit = r["unit"] or "TMN"
            v = r["v"]
            if unit != new_quote:
                if not r["usdt_tmn"]:
                    continue
                v = v / r["usdt_tmn"] if new_quote == "USDT" else v * r["usdt_tmn"]
            peak = v if peak is None else max(peak, v)
        actions.append(f"equity peak re-expressed in {new_quote}: {peak:,.2f}" if peak is not None
                       else "no equity history to convert")
        prefixes = ("last_bar:", "last_signal:", "last_optimize:", "core_", "stale:")
        keys = [r["key"] for r in self.rows("SELECT key FROM kv")
                if r["key"] in ("sod", "universe", "universe_prev", "status", "bench_start", "equity_peak")
                or r["key"].startswith(prefixes)]
        actions.append(f"reset {len(keys)} {old}-denominated state keys (day start, universe, last bars, ...)")
        if dry_run:
            return ["DRY RUN"] + actions
        for sym in [s for s in self.positions() if not s.endswith(new_quote)]:
            self.drop_position(sym)
        for k in keys:
            self.x("DELETE FROM kv WHERE key=?", (k,))
        if peak is not None:
            self.set("equity_peak", peak)
        self.set("quote", new_quote)
        self.event("migration", f"journal switched from {old} to {new_quote}: " + "; ".join(actions))
        return actions
