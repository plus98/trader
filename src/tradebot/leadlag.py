"""Lead-lag recorder: does Nobitex follow Binance late enough to buy in between? PAPER ONLY.

A separate program (``python -m tradebot.leadlag``). It needs no account: it reads Binance's
public price stream and Nobitex's public order-book stream, holds no API keys, loads no .env and
can place no orders.

Pre-registered rule (written before any live data was seen; do not tune it afterwards)
  trigger   a coin's Binance price is >= 1.0% above its lowest price of the last 60 seconds
  lagging   over the same seconds the Nobitex mid moved at most HALF as much
  tradable  Nobitex spread <= 0.6% and >= $20 offered within 0.1% of the best ask
  entry     paper buy at the Nobitex ASK two seconds after the trigger (order latency)
  exit      paper sell at the Nobitex BID 15 minutes later; fees on both sides
  gate      >= 40 such trades on >= 10 different days, day-average >= +0.3% per trade, t >= 2,
            and still positive without the three best coins
Every trigger is stored, lagging or not, with the bid at 1/5/15/30/60 minutes and the price path
around it, so other exits can be studied later as *exploration* without touching the gate.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
import sqlite3
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("leadlag")

TRIGGER_PCT = 1.0
WINDOW_S = 60
ENTRY_DELAY_S = 2
EXIT_S = 900
CHECKPOINTS = ((60, "bid_1m"), (300, "bid_5m"), (900, "bid_15m"), (1800, "bid_30m"), (3600, "bid_60m"))
MAX_SPREAD_PCT = 0.6
MIN_DEPTH_USD = 20.0
ALIVE_S = 8                      # a feed silent for longer than this is treated as down
FEES = {"USDT": 0.0013, "TMN": 0.0025}
GATE = {"min_trades": 40, "min_days": 10, "min_day_avg_pct": 0.3, "min_t": 2.0}
RULE = (f"Binance jumps >= {TRIGGER_PCT:g}% within {WINDOW_S}s while Nobitex moved at most half as much: "
        f"paper buy at the Nobitex ask {ENTRY_DELAY_S}s later, sell at the bid after {EXIT_S // 60} min")

BINANCE_WS = ("wss://data-stream.binance.vision/stream?streams=", "wss://stream.binance.com:9443/stream?streams=")
NOBITEX_WS = "wss://ws.nobitex.ir/connection/websocket"
SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, base TEXT, quote TEXT,
  bn_jump_pct REAL, jump_secs REAL, loc_ret_pct REAL, bn_price REAL,
  bid REAL, ask REAL, spread_pct REAL, depth_usd REAL, loc_age_s REAL, fee REAL,
  entry_ask REAL, bid_1m REAL, bid_5m REAL, bid_15m REAL, bid_30m REAL, bid_60m REAL,
  bn_15m REAL, path TEXT, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cadence (hour INTEGER, symbol TEXT, updates INTEGER, max_gap_s REAL,
  PRIMARY KEY (hour, symbol));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


@dataclass
class Market:
    symbol: str          # our name, e.g. ZECUSDT or ZECTMN
    base: str            # Binance base asset, e.g. ZEC
    quote: str           # USDT or TMN
    channel: str         # Nobitex stream channel


@dataclass
class Event:
    id: int
    t0: float
    symbol: str
    base: str
    path: list = field(default_factory=list)       # [seconds from trigger, binance price, bid, ask]
    filled: set = field(default_factory=set)


def binance_base(nobitex_base: str) -> str:
    """Nobitex quotes some coins in bundles (1M_PEPE, 1K_SHIB); returns are the same either way."""
    return re.sub(r"^\d+[KM]?_", "", nobitex_base.upper())


def top_of_book(bids: list, asks: list) -> tuple[float, float, float] | None:
    """Best bid, best ask and the quote-currency amount offered within 0.1% of the best ask."""
    try:
        b = [(float(p), float(q)) for p, q in bids if float(q) > 0]
        a = [(float(p), float(q)) for p, q in asks if float(q) > 0]
    except (TypeError, ValueError):
        return None
    if not a or not b:
        return None
    bid, ask = max(p for p, _ in b), min(p for p, _ in a)
    if bid <= 0 or ask <= 0 or bid >= ask * 1.05:           # crossed far beyond noise: bad snapshot
        return None
    return bid, ask, sum(p * q for p, q in a if p <= ask * 1.001)


class LeadLag:
    """All the logic, driven by on_binance / on_book / tick(now). No network, no clock of its own."""

    def __init__(self, db_path: str | Path, markets: list[Market] | None = None):
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.executescript(SCHEMA)
        self.db.execute("UPDATE events SET done=2 WHERE done=0")          # left open by a restart: unusable
        self.db.commit()
        self.markets: dict[str, Market] = {}
        self.bn_last: dict[str, float] = {}
        self.bn_alive = 0.0
        self.loc_last: dict[str, tuple[float, float, float, float]] = {}  # symbol -> ts, bid, ask, depth
        self.loc_alive = 0.0
        self.bn: dict[str, deque] = {}
        self.loc: dict[str, deque] = {}
        self.open: dict[str, Event] = {}
        self.cool: dict[str, float] = {}
        self.usdt_tmn = 0.0
        self._cad: dict[str, list] = {}                                   # symbol -> [hour, updates, max_gap, last_ts]
        self.set_markets(markets or [])

    # ------------------------------------------------------------------ feeds
    def set_markets(self, markets: list[Market]) -> None:
        self.markets = {m.symbol: m for m in markets}
        for m in markets:
            self.bn.setdefault(m.base, deque(maxlen=WINDOW_S + 10))
            self.loc.setdefault(m.symbol, deque(maxlen=WINDOW_S + 10))

    def on_binance(self, base: str, price: float, ts: float) -> None:
        self.bn_alive = ts
        if price > 0:
            self.bn_last[base] = price

    def on_book(self, symbol: str, bid: float, ask: float, depth: float, ts: float) -> None:
        self.loc_alive = ts
        if symbol == "USDTTMN":
            self.usdt_tmn = (bid + ask) / 2
        prev = self.loc_last.get(symbol)
        self.loc_last[symbol] = (ts, bid, ask, depth)
        hour = int(ts) // 3600 * 3600
        c = self._cad.get(symbol)
        if c is None or c[0] != hour:
            if c is not None:
                self._save_cadence(symbol, c)
            c = self._cad[symbol] = [hour, 0, 0.0, ts]
        c[1] += 1
        if prev:
            c[2] = max(c[2], ts - c[3])
        c[3] = ts

    def _save_cadence(self, symbol: str, c: list) -> None:
        self.db.execute("INSERT OR REPLACE INTO cadence(hour, symbol, updates, max_gap_s) VALUES(?,?,?,?)",
                        (c[0], symbol, c[1], round(c[2], 2)))

    # ------------------------------------------------------------------- tick
    def tick(self, now: float) -> None:
        """Once per second: sample both feeds, advance open paper trades, look for new triggers."""
        bn_ok, loc_ok = now - self.bn_alive <= ALIVE_S, now - self.loc_alive <= ALIVE_S
        if bn_ok:
            for base, dq in self.bn.items():
                if base in self.bn_last:
                    dq.append((now, self.bn_last[base]))
        if loc_ok:
            for sym, dq in self.loc.items():
                if sym in self.loc_last:
                    _, bid, ask, _ = self.loc_last[sym]
                    dq.append((now, bid, ask))
        for ev in list(self.open.values()):
            self._advance(ev, now, bn_ok, loc_ok)
        if bn_ok and loc_ok:
            self._detect(now)

    def _detect(self, now: float) -> None:
        for base, dq in self.bn.items():
            if len(dq) < WINDOW_S // 2 or dq[-1][0] != now:
                continue
            window = [(t, p) for t, p in dq if now - WINDOW_S <= t < now]
            if len(window) < WINDOW_S // 2:
                continue
            t_min, p_min = min(window, key=lambda x: x[1])
            jump = (dq[-1][1] / p_min - 1) * 100
            if jump < TRIGGER_PCT:
                continue
            for m in self.markets.values():
                if m.base != base or m.symbol in self.open or now < self.cool.get(m.symbol, 0):
                    continue
                self._open(m, now, jump, now - t_min, t_min, dq[-1][1])

    def _open(self, m: Market, now: float, jump: float, secs: float, t_min: float, bn_price: float) -> None:
        last, hist = self.loc_last.get(m.symbol), self.loc[m.symbol]
        ref = [(t, b, a) for t, b, a in hist if t <= t_min]
        if not last or not ref or last[1] <= 0 or last[2] <= 0:
            return
        ts, bid, ask, depth = last
        _, rb, ra = ref[-1]
        loc_ret = ((bid + ask) / (rb + ra) - 1) * 100
        rate = 1.0 if m.quote == "USDT" else self.usdt_tmn
        depth_usd = depth / rate if rate else None
        cur = self.db.execute(
            """INSERT INTO events(ts, symbol, base, quote, bn_jump_pct, jump_secs, loc_ret_pct, bn_price, bid, ask,
               spread_pct, depth_usd, loc_age_s, fee) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (int(now), m.symbol, m.base, m.quote, round(jump, 4), round(secs, 1), round(loc_ret, 4), bn_price,
             bid, ask, round((ask / bid - 1) * 100, 4), depth_usd, round(now - ts, 1), FEES[m.quote]))
        ev = Event(cur.lastrowid, now, m.symbol, m.base)
        bn_hist = dict(self.bn[m.base])
        ev.path = [[round(t - now, 1), bn_hist.get(t), b, a] for t, b, a in hist if t < now]
        self.open[m.symbol] = ev
        self.cool[m.symbol] = now + EXIT_S
        self.db.commit()
        log.info("trigger %s: Binance +%.2f%% in %.0fs, Nobitex %+.2f%%, spread %.2f%%",
                 m.symbol, jump, secs, loc_ret, (ask / bid - 1) * 100)

    def _advance(self, ev: Event, now: float, bn_ok: bool, loc_ok: bool) -> None:
        rel = now - ev.t0
        last = self.loc_last.get(ev.symbol) if loc_ok else None
        bn = self.bn_last.get(ev.base) if bn_ok else None
        if rel <= 120 or int(rel) % 15 == 0:
            ev.path.append([round(rel, 1), bn, last[1] if last else None, last[2] if last else None])
        updates = {}
        if "entry_ask" not in ev.filled and rel >= ENTRY_DELAY_S:
            ev.filled.add("entry_ask")
            updates["entry_ask"] = last[2] if last else None          # feed down at entry time: no trade
        for secs, col in CHECKPOINTS:
            if col not in ev.filled and rel >= secs:
                ev.filled.add(col)
                updates[col] = last[1] if last else None
                if col == "bid_15m":
                    updates["bn_15m"] = bn
        done = rel >= CHECKPOINTS[-1][0]
        if done or "bid_15m" in updates:
            updates["path"] = json.dumps(ev.path, separators=(",", ":"))
        if done:
            updates["done"] = 1
            del self.open[ev.symbol]
        if updates:
            self.db.execute(f"UPDATE events SET {', '.join(k + '=?' for k in updates)} WHERE id=?",
                            (*updates.values(), ev.id))
            self.db.commit()

    def heartbeat(self, now: float) -> None:
        for sym, c in self._cad.items():
            self._save_cadence(sym, c)
        for k, v in (("heartbeat", int(now)), ("markets", ",".join(sorted(self.markets))),
                     ("binance_alive", int(self.bn_alive)), ("nobitex_alive", int(self.loc_alive))):
            self.db.execute("INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (k, str(v)))
        self.db.commit()


# -------------------------------------------------------------------- scoring
def scoreboard(db_path: str | Path, now: float | None = None) -> dict | None:
    """Same shape as the other paper experiments, so the dashboard shows it in the same card."""
    if not Path(db_path).exists():
        return None
    now = now or time.time()
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT * FROM events WHERE done != 2 ORDER BY ts")]
    meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
    cad = db.execute("SELECT AVG(updates / 3600.0), AVG(max_gap_s) FROM cadence WHERE updates > 600").fetchone()
    db.close()

    def tradable(r):
        return r["spread_pct"] is not None and r["spread_pct"] <= MAX_SPREAD_PCT and (r["depth_usd"] or 0) >= MIN_DEPTH_USD

    def net(r, col="bid_15m"):
        if not r["entry_ask"] or not r[col]:
            return None
        return (r[col] * (1 - r["fee"]) / (r["entry_ask"] * (1 + r["fee"])) - 1) * 100

    primary = [r for r in rows if tradable(r) and r["loc_ret_pct"] <= r["bn_jump_pct"] / 2]
    followed = [r for r in rows if tradable(r) and r["loc_ret_pct"] > r["bn_jump_pct"] / 2]
    closed = [(r, n) for r in primary if (n := net(r)) is not None]
    still_open = [r for r in primary if r["bid_15m"] is None and r["done"] == 0 and now - r["ts"] < EXIT_S + 30]
    days: dict[int, list[float]] = {}
    for r, n in closed:
        days.setdefault(r["ts"] // 86400, []).append(n)
    day_avg = [statistics.mean(v) for v in days.values()]
    t = None
    if len(day_avg) >= 3 and (sd := statistics.stdev(day_avg)) > 0:
        t = statistics.mean(day_avg) / (sd / math.sqrt(len(day_avg)))
    by_sym: dict[str, float] = {}
    for r, n in closed:
        by_sym[r["base"]] = by_sym.get(r["base"], 0) + n
    best3 = set(sorted(by_sym, key=by_sym.get)[-3:])
    rest = [n for r, n in closed if r["base"] not in best3]

    def avg(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.mean(xs), 3) if xs else None

    out = {
        "name": "lead_lag", "rule": RULE,
        "open": len(still_open), "closed": len(closed), "days": len(days),
        "avg_pct": avg(n for _, n in closed), "day_avg_pct": avg(day_avg),
        "win_rate": round(sum(n > 0 for _, n in closed) / len(closed), 3) if closed else None,
        "avg_entry_spread_pct": avg(r["spread_pct"] for r in primary),
        "t_stat": round(t, 2) if t is not None else None,
        "by_quote": {q: avg(n for r, n in closed if r["quote"] == q) for q in ("USDT", "TMN")
                     if any(r["quote"] == q for r, _ in closed)},
        "gate": dict(GATE),
        "recent": [{"symbol": r["symbol"], "entry_ts": r["ts"], "entry_price": r["entry_ask"],
                    "entry_spread_pct": r["spread_pct"], "exit_ts": r["ts"] + EXIT_S if r["bid_15m"] else None,
                    "ret_pct": round(n, 3) if (n := net(r)) is not None else None} for r in primary[-15:]][::-1],
        # context for judging the idea (not part of the gate)
        "all_triggers": len(rows), "untradable": sum(not tradable(r) for r in rows),
        "already_followed_avg_pct": avg(net(r) for r in followed),
        "without_best3_avg_pct": avg(rest),
        "by_exit_pct": {col[4:]: avg(net(r, col) for r in primary) for _, col in CHECKPOINTS},
        "entry_delay_cost_pct": avg((r["entry_ask"] / r["ask"] - 1) * 100 for r in primary if r["entry_ask"] and r["ask"]),
        "nobitex_updates_per_sec": round(cad[0], 2) if cad and cad[0] else None,
        "nobitex_avg_longest_gap_s": round(cad[1], 1) if cad and cad[1] else None,
        "markets": len((meta.get("markets") or "").split(",")) if meta.get("markets") else 0,
        "heartbeat": int(meta.get("heartbeat") or 0),
    }
    out["passed"] = bool(len(closed) >= GATE["min_trades"] and len(days) >= GATE["min_days"]
                         and (out["day_avg_pct"] or 0) >= GATE["min_day_avg_pct"] and (t or 0) >= GATE["min_t"]
                         and (out["without_best3_avg_pct"] or 0) > 0)
    return out


def report(s: dict | None, now: float | None = None) -> str:
    if not s:
        return "lead-lag recorder: no data yet (start it with scripts/agent.sh leadlag start)"
    age = int((now or time.time()) - s["heartbeat"])
    g = s["gate"]

    def p(x):
        return "-" if x is None else f"{x:+.2f}%"
    lines = [
        f"recorder : {'OK' if age < 180 else 'NOT updating'} (last beat {age}s ago), {s['markets']} Nobitex markets, "
        f"{s['nobitex_updates_per_sec'] or '-'} book updates/s per market",
        f"rule     : {s['rule']}",
        f"triggers : {s['all_triggers']} seen, {s['untradable']} untradable (wide spread / thin book), "
        f"{s['closed']} counted paper trades on {s['days']} days, {s['open']} open",
        f"result   : avg {p(s['avg_pct'])} per trade, win rate "
        f"{'-' if s['win_rate'] is None else format(s['win_rate'], '.0%')}, day-average {p(s['day_avg_pct'])}, "
        f"t = {s['t_stat'] if s['t_stat'] is not None else '-'}, without the 3 best coins {p(s['without_best3_avg_pct'])}",
        "by exit  : " + "  ".join(f"{k} {p(v)}" for k, v in s["by_exit_pct"].items())
        + f"   (cost of the 2-second delay {p(s['entry_delay_cost_pct'])}; when Nobitex had already followed {p(s['already_followed_avg_pct'])})",
        f"gate     : {'PASSED' if s['passed'] else 'not passed'} - needs {g['min_trades']} trades on {g['min_days']} days, "
        f"day-average >= {g['min_day_avg_pct']}%, t >= {g['min_t']}, positive without the 3 best coins",
    ]
    for r in s["recent"][:8]:
        lines.append(f"  {time.strftime('%m-%d %H:%M', time.gmtime(r['entry_ts']))} {r['symbol']:12} "
                     f"spread {r['entry_spread_pct']:.2f}%  {'open' if r['ret_pct'] is None else format(r['ret_pct'], '+.2f') + '%'}")
    return "\n".join(lines)


# -------------------------------------------------------------------- network
def pick_markets(max_usdt: int = 20, max_tmn: int = 10) -> list[Market]:
    """Liquid Nobitex markets whose coin also trades on Binance (public data only)."""
    import httpx

    from .exchange.nobitex import NobitexExchange, to_nobitex
    stats = NobitexExchange(api_key="", private_key="").market_stats()
    info = httpx.get("https://data-api.binance.vision/api/v3/exchangeInfo", timeout=30).json()
    listed = {s["baseAsset"] for s in info["symbols"] if s["status"] == "TRADING" and s["quoteAsset"] == "USDT"}
    rate = stats["USDTTMN"].last if "USDTTMN" in stats else 0
    picked: dict[str, list] = {"USDT": [], "TMN": []}
    for sym, s in stats.items():
        quote = "USDT" if sym.endswith("USDT") else "TMN" if sym.endswith("TMN") else None
        if not quote or sym == "USDTTMN" or s.spread_pct is None:
            continue
        base = binance_base(sym[:-len(quote)])
        vol = s.quote_volume_24h / (rate if quote == "TMN" else 1) if (quote == "USDT" or rate) else 0
        floor, max_spread = (15_000, 0.6) if quote == "USDT" else (50_000, 0.5)
        if base in listed and base not in ("USDC", "FDUSD", "DAI", "TUSD") and vol >= floor and s.spread_pct <= max_spread:
            picked[quote].append((vol, Market(sym, base, quote, f"public:orderbook-{to_nobitex(sym)}")))
    out = [m for q, n in (("USDT", max_usdt), ("TMN", max_tmn))
           for _, m in sorted(picked[q], key=lambda x: -x[0])[:n]]
    return out


async def binance_loop(core: LeadLag) -> None:
    import websockets
    back = 1
    while True:
        bases = sorted({m.base for m in core.markets.values()})
        streams = "/".join(f"{b.lower()}usdt@miniTicker" for b in bases)
        for host in BINANCE_WS:
            try:
                async with websockets.connect(host + streams, open_timeout=20, ping_interval=20) as ws:
                    log.info("Binance connected (%d coins)", len(bases))
                    back, since = 1, time.time()
                    async for raw in ws:
                        d = json.loads(raw).get("data") or {}
                        s = d.get("s", "")
                        if s.endswith("USDT") and d.get("c"):
                            core.on_binance(s[:-4], float(d["c"]), time.time())
                        if time.time() - since > 600 and sorted({m.base for m in core.markets.values()}) != bases:
                            break                                    # market list changed: resubscribe
                        if time.time() - since > 43200:
                            break
                break
            except Exception as e:
                log.warning("Binance feed (%s): %s", host.split("/")[2], repr(e)[:120])
        await asyncio.sleep(back)
        back = min(back * 2, 60)


async def nobitex_loop(core: LeadLag, max_usdt: int, max_tmn: int) -> None:
    import websockets
    back = 1
    while True:
        try:
            markets = await asyncio.to_thread(pick_markets, max_usdt, max_tmn)
            if markets:
                core.set_markets(markets)
            by_channel = {m.channel: m.symbol for m in core.markets.values()}
            by_channel["public:orderbook-USDTIRT"] = "USDTTMN"
            async with websockets.connect(NOBITEX_WS, open_timeout=20, ping_interval=None, max_size=4_000_000) as ws:
                await ws.send(json.dumps({"connect": {}, "id": 1}))
                for i, ch in enumerate(by_channel, start=2):
                    await ws.send(json.dumps({"subscribe": {"channel": ch}, "id": i}))
                log.info("Nobitex connected (%d markets)", len(by_channel) - 1)
                back, since = 1, time.time()
                while time.time() - since < 43200:                   # twice a day: reconnect and re-pick markets
                    raw = await asyncio.wait_for(ws.recv(), 60)
                    for line in (raw if isinstance(raw, str) else raw.decode()).split("\n"):
                        line = line.strip()
                        if line == "{}":
                            await ws.send("{}")                      # Centrifugo ping -> pong
                            continue
                        if not line or '"push"' not in line:
                            continue
                        push = json.loads(line)["push"]
                        sym, data = by_channel.get(push.get("channel")), (push.get("pub") or {}).get("data")
                        if isinstance(data, str):
                            data = json.loads(data)
                        if sym and isinstance(data, dict):
                            top = top_of_book(data.get("bids") or [], data.get("asks") or [])
                            if top:
                                core.on_book(sym, *top, time.time())
        except Exception as e:
            log.warning("Nobitex feed: %s", repr(e)[:160])
        await asyncio.sleep(back)
        back = min(back * 2, 60)


async def clock(core: LeadLag) -> None:
    nxt, beat = math.floor(time.time()) + 1.0, 0.0
    while True:
        await asyncio.sleep(max(0.0, nxt - time.time()))
        now = time.time()
        try:
            core.tick(float(int(now)))
            if now - beat >= 60:
                core.heartbeat(now)
                beat = now
        except Exception:
            log.exception("tick failed")
        nxt = max(nxt + 1.0, math.floor(time.time()) + 1.0)


async def run(db: str, max_usdt: int, max_tmn: int) -> None:
    core = LeadLag(db)
    await asyncio.gather(nobitex_loop(core, max_usdt, max_tmn), _when_ready(core), clock(core))


async def _when_ready(core: LeadLag) -> None:
    while not core.markets:
        await asyncio.sleep(1)
    await binance_loop(core)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="Binance -> Nobitex lead-lag recorder (paper only, no keys)")
    p.add_argument("--db", default="data/leadlag.db")
    p.add_argument("--max-usdt", type=int, default=20)
    p.add_argument("--max-tmn", type=int, default=10)
    p.add_argument("--score", action="store_true", help="print the scoreboard and exit")
    a = p.parse_args(argv)
    if a.score:
        print(report(scoreboard(a.db)))
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run(a.db, a.max_usdt, a.max_tmn))


if __name__ == "__main__":
    main()
