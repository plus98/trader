# Self-improving trading agent

Rule-based strategies propose trades, a hard-coded risk manager sizes them, **Claude reviews
every entry (and can only veto)**, and four feedback loops make the agent better over time.
Wallex (Iranian crypto exchange) is the first venue; the design is venue-neutral so forex, the
Tehran Stock Exchange or metals can be added as adapters.

```
             ┌────────────── self-improvement (bounded) ───────────────┐
             │ walk-forward champion/challenger · post-mortem lessons   │
             │ veto calibration · channel reliability scoring           │
             └───────▲───────────────────▲───────────────────▲─────────┘
candles ─► strategy ─┴─► guards ─► risk sizing ─► Claude review ─► order ─► journal ─► dashboard
                         (kill switch, stale data,    (veto only)      (marketable
signal channels ─► Claude parser ─► "expert opinions" ──┘                limit, IOC)
```

## Quick start

```bash
uv venv .venv && uv pip install --python .venv/bin/python -e ".[dev]"
cp config.example.yaml config.yaml      # edit symbols / risk
cp .env.example .env                    # WALLEX_API_KEY for live; ANTHROPIC_API_KEY optional
claude                                  # log in once if you use your Claude subscription

.venv/bin/tradebot analyze BTCTMN -t 4h
.venv/bin/tradebot backtest BTCTMN -s all -t 4h -d 365
.venv/bin/tradebot run                  # paper trading + dashboard at http://127.0.0.1:8765
```

**Live trading** requires all three: `mode: live` in `config.yaml`, `WALLEX_API_KEY` in `.env`
(Read + Trade permissions only, never Withdrawal), and `tradebot run --live` followed by typing
`LIVE`. Start with the small `max_order_quote` cap and raise it deliberately.

## Claude: subscription or API

`llm.backend: auto` uses `ANTHROPIC_API_KEY` if it is set, otherwise your **Claude subscription**
through the Claude Code CLI (`claude -p`, logged in once with `claude`). Either way:

* **Watchers are free.** The Python engine watches prices, stops and strategy signals; no
  tokens are spent while nothing happens.
* **Claude runs only on a trigger**: a closed-bar entry signal that already passed the guards
  and risk sizing. Each trigger is ONE short, tool-less call that must answer in a JSON schema
  (measured: ~9 s, ~5k input / ~0.7k output tokens). Claude decides; the engine places the
  order, so the hard caps always apply and a channel post can never talk an agent into trading.
* **Batched background work**: channel posts are parsed in one call per 15 posts every
  `signals.poll_minutes`; a lesson is one call per closed trade.
* **Budget**: `llm.max_calls_per_day` (default 60). Background work stops at 80% so entry
  reviews always have headroom. Every call is logged and shown on the dashboard.
* The CLI subprocess runs in an empty sandbox dir with no tools, MCP servers, project settings
  or session history, and without exchange/messenger secrets in its environment.
* If Claude is unavailable (subscription usage limit, budget, network), entries follow
  `review.on_error` (default `reject`); queued channel posts wait for the next poll.

`tradebot review BTCTMN` asks Claude about a hypothetical entry right now (one call).

## Portfolio mode (manage what is already in the account)

With `portfolio.adopt_holdings: true` the agent manages the whole account, not just cash:

* coins already held on a traded market (worth >= `min_order_quote`) are **adopted** as positions
  with a wider stop (`adopted_stop_atr_mult`, default 3 ATR) and the usual trailing stop;
* when an approved entry needs more Toman than is free, it first sells `funding_assets`
  (e.g. USDT), then - with `rotation: true` - part of the **weakest** open position, but only if
  its trend score is lower than the coin being bought by `rotation_margin`;
* the funding plan is part of what Claude reviews, so Claude can veto a rotation;
* before every entry the real order book is walked; thin books (slippage above
  `max_slippage_pct`) and illiquid markets (`min_volume_24h_quote`) are skipped.

Wallex's instant-exchange (OTC) desk is *not* used: measured on 2026-12-01 its quotes were
0.75-1.5% worse than the order book on each side, vs. a 0.30% taker fee on TMN spot pairs.

## Account value in Toman and dollars

The dashboard charts the value of **everything** in the account over time, in Toman (Wallex
prices) and in US dollars. Dollars use the free-market USD rate from [nerkh.io](https://docs.nerkh.io)
(`NERKH_API_TOKEN` in `.env`), falling back to Wallex's USDT price before the first rate.
nerkh.io is limited to **6 calls per rolling 24 h** (`rates.nerkh_max_calls_per_day`), shared by
all processes through `data/shared.db`; failed calls count, a 460 quota error pauses calls for
24 h, and one call (`/v2/prices/json/all`) brings ~43 prices: USD/EUR/AED..., 18k gold gram,
mesghal, Emami/Bahar coins, gold/silver ounce ($), crypto. `tradebot rates` shows the latest
stored prices without spending a call.

## Running unattended

```bash
tmux new -d -s tradebot scripts/run_live.sh   # restarts the agent 30 s after any exit
tmux attach -t tradebot                       # watch (detach: Ctrl-b d)
.venv/bin/tradebot kill --mode live           # stop new entries (stops still protect positions)
tmux kill-session -t tradebot                 # stop everything
```
Logs: `data/logs/live.log`. Dashboard: http://127.0.0.1:8765 (use an SSH tunnel from elsewhere).

## What each part does

| Part | File | Notes |
|---|---|---|
| Venue adapters | `exchange/` | `wallex.py` (verified against the live public API), `paper.py` (real prices, simulated fills). Registry in `base.py`. |
| Strategies | `strategies/library.py` | EMA cross, RSI reversion, Donchian breakout, MACD trend, Bollinger reversion, Ensemble vote. Each declares a `param_space` for the optimizer. |
| Portfolio | `portfolio.py` | Adoption, funding plan (cash first, then rotation out of the weakest position), order-book slippage estimate, trend score. |
| Risk | `risk.py` | ATR stops, fixed-fractional sizing, hard order cap, daily loss limit, trade-count limit, losing-streak pause, stepped drawdown de-risking, probation for new params. Stops only move up. |
| Claude | `llm.py` | Backends (subscription CLI / API) behind a metered wrapper with a daily budget. Entry review (approve/reject + confidence), batched channel-post parser (Persian aware), post-mortem lessons. JSON-schema outputs. |
| Signals | `signals/` | Sources: JSONL inbox (works now), Telegram (Telethon), Bale bot. Each call is scored against real prices; reliability uses a Beta(2,2) prior. |
| Learning | `learning.py` | The four self-improvement loops (below). |
| Engine | `engine.py` | The loop. Exits are never sent to Claude. Optimization runs in a background thread. |
| Journal | `journal.py` | SQLite (`data/<mode>/journal.db`): fills, trades, decisions, lessons, signals, optimizations. |
| Dashboard | `dashboard/` | Read-only page, no buttons, binds to 127.0.0.1. |
| Claude Code skill | `.claude/skills/trading/SKILL.md` | Lets Claude in the terminal analyze, backtest, optimize and report via the CLI. |

## Self-improvement (and its limits)

1. **Walk-forward champion/challenger**: every strategy × parameter set is fitted on the
   last `train_days`, the best are tested on the following unseen `test_days`. A challenger
   replaces the current setup only if, out of sample, it is profitable, made >= 5 trades,
   beats the current setup by `min_improvement`, and keeps >= 30% of its training score
   (walk-forward efficiency; lower means overfit). New parameters then trade at half risk for
   `probation_trades` trades.
2. **Post-mortem lessons**: after every closed trade Claude answers *execution or strategy?
   good or bad process? asset or market?* and writes one testable lesson. Only the newest
   `max_lessons` stay active; they are shown to the reviewer on every entry.
3. **Veto calibration**: every vetoed trade is simulated with its planned stop/target. The
   reviewer sees whether its vetoes have been saving or costing money.
4. **Channel reliability**: every channel call is scored (target before stop, or the 48h
   move). Opinions reach Claude with their track record; `can_originate` lets proven channels
   propose trades (still subject to risk + review).

Self-improvement can never change risk limits, mode, or order caps.

## Adding a venue (forex, TSE, gold…)

```python
from tradebot.exchange.base import Exchange, register
from tradebot.models import AssetClass, MarketInfo

@register("my_broker")
def _factory(api_key=None, **kw): return MyBroker(api_key)

class MyBroker(Exchange):
    def markets(self): ...            # MarketInfo(asset_class=AssetClass.STOCK, lot_size=..., price_band_pct=5)
    def candles(self, symbol, timeframe, start, end): ...
    def orderbook(self, symbol): ...
    def balances(self): ...
    def place_limit_order(self, symbol, side, quantity, price, client_id): ...
    def get_order(self, client_id): ...
    def cancel_order(self, client_id): ...
    def is_market_open(self, symbol, now): ...   # e.g. TSE Sat–Wed 09:00–12:30 Tehran
```

Then set `exchange.name: my_broker`. Short selling / leverage (forex, futures) will need a
`direction` on `Position`; everything else is shared.

## Wallex notes (verified 2026-12-01)

* Candles: only resolutions `1`, `60` and `D` really work; others are built by aggregation.
  Max ~600 bars per call, so the client pages.
* Some markets (e.g. `USDTTMN`) disable market orders, so the agent always uses marketable
  LIMIT orders and cancels any unfilled remainder.
* No testnet. Unverified without a key: exact order status values and whether balance `value`
  includes `locked` (we assume it does, which under-estimates free funds = safe). Run
  `tradebot balance` once after adding a key and compare with the Wallex app.

## Tests

`.venv/bin/pytest -q`: indicators, sizing, backtest cost model, Wallex request/response
handling (mocked HTTP), paper fills, engine end-to-end with a fake venue and scripted Claude,
channel scoring, optimizer guardrails.

Not financial advice. Backtests over-state live results; start small.
