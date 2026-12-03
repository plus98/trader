"""Configuration: YAML file + environment variables (secrets only in env / .env)."""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ExchangeCfg:
    name: str = "wallex"
    base_url: str = "https://api.wallex.ir"
    timeout: float = 15.0


@dataclass
class StrategyCfg:
    name: str = "ensemble"
    params: dict = field(default_factory=dict)


@dataclass
class RiskCfg:
    risk_per_trade_pct: float = 1.0      # % of equity lost if the stop is hit
    max_position_pct: float = 25.0       # max % of equity in one position
    max_order_quote: float = 50_000_000  # HARD cap per order in quote currency (e.g. Toman)
    min_order_quote: float = 200_000     # skip orders smaller than this
    max_daily_loss_pct: float = 3.0      # stop opening trades for the day after this
    max_trades_per_day: int = 6
    max_open_positions: int = 4          # correlated coins: cap how many longs run at once
    max_consecutive_losses: int = 4      # pause entries after N losses in a row
    stop_atr_mult: float = 2.0
    take_profit_r: float = 2.5           # take profit at N x initial risk (0 = off)
    trailing_atr_mult: float = 3.0       # trailing stop distance in ATRs (0 = off)
    fee_rate: float = 0.003              # used in backtest/paper; live reads the account fee
    max_slippage_pct: float = 0.3        # limit price offset beyond best price
    max_spread_pct: float = 0.8          # skip entries when spread is wider
    # [drawdown %, risk multiplier] steps, measured from the equity peak
    drawdown_steps: list = field(default_factory=lambda: [[5, 0.75], [10, 0.5], [15, 0.25]])
    losing_streak_cut_after: int = 3     # halve risk after N losses in a row
    probation_trades: int = 5            # half risk for the first N trades after a param change
    stale_data_bars: float = 2.5         # no entries if the newest closed bar is older than this


@dataclass
class ExecutionCfg:
    fill_timeout_seconds: float = 20.0


@dataclass
class ReviewCfg:
    enabled: bool = True
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    min_confidence: float = 0.6
    on_error: str = "reject"             # reject | approve  (what to do if Claude is unreachable)


@dataclass
class PortfolioCfg:
    adopt_holdings: bool = True          # coins already held (>= min order) become managed positions
    adopted_stop_atr_mult: float = 3.0   # wider stop for adopted holdings than for fresh entries
    funding_assets: list = field(default_factory=lambda: ["USDT"])  # sold for quote when needed
    rotation: bool = True                # may sell a weaker open position to buy a stronger coin
    rotation_margin: float = 0.02        # buy coin's trend score must beat the sold one's by this
    max_capital_pct: float = 100.0       # total exposure cap (% of equity)
    min_volume_24h_quote: float = 1e8    # liquidity floor for entries (quote currency)


@dataclass
class CoreCfg:
    """Core trend allocation (see allocator.py): hold each asset only while its daily close is
    above its SMA (with a hysteresis band); the rest stays in the quote currency."""
    enabled: bool = False
    assets: dict = field(default_factory=lambda: {"BTCUSDT": 0.5, "XAUTUSDT": 0.3})
    sma: int = 100
    band_pct: float = 2.0
    drift_pct: float = 10.0              # rebalance when a weight is this many points off target
    catastrophic_stop_pct: float = 25.0  # backstop only; the trend rule is the normal exit
    max_spread_pct: float = 1.0          # gold trades with ~0.5% spread
    satellite_max_pct: float = 20.0      # share of equity the breakout satellite may use
    dry_run: bool = False                # log the orders it would place, place none


@dataclass
class SweepCfg:
    """Move idle Toman into USDT (BUY on USDTTMN). Halts/caps by the central bank are expected:
    a failed sweep backs off and retries later."""
    enabled: bool = False
    min_order_tmn: float = 100_000
    max_usdt_per_day: float = 1_000
    every_minutes: float = 60
    max_premium_pct: float = 3.0         # skip if USDT costs this much more than the free-market dollar


@dataclass
class UniverseCfg:
    """Scan every market; trade only the liquid ones. ``symbols`` stay as the always-managed core."""
    enabled: bool = True
    min_volume_24h_quote: float = 5e9    # 5B Toman/day (~$17k) - below this, spread+fees eat the edge
    max_spread_pct: float = 0.5
    max_symbols: int = 25                # most liquid eligible markets considered for entries
    max_entries_per_bar: int = 3         # best-ranked BUY signals that go to review per candle
    rescan_minutes: float = 60
    exclude: list = field(default_factory=lambda: ["USDT", "USDC", "DAI", "TUSD", "BUSD", "FDUSD", "USDS", "USDE"])


@dataclass
class LLMCfg:
    backend: str = "auto"                # auto | subscription (claude CLI) | api (ANTHROPIC_API_KEY)
    max_calls_per_day: int = 60          # safety valve; reviews keep the last 20% for themselves
    timeout_seconds: float = 240.0
    cli_path: str = "claude"


@dataclass
class SignalsCfg:
    enabled: bool = False
    sources: list = field(default_factory=list)  # see config.example.yaml
    max_age_hours: float = 12.0
    poll_minutes: float = 15.0           # how often channels are checked for new posts
    parse_min_batch: int = 8             # trade-call posts: parse once this many are queued...
    parse_max_wait_minutes: float = 60   # ...or the oldest has waited this long
    macro_min_batch: int = 10            # news posts: same idea, less urgent
    macro_max_wait_minutes: float = 120
    can_originate: bool = False          # may a trusted channel signal propose a trade by itself?
    min_reliability: float = 0.55        # channel hit-rate needed to originate
    parse_model: str = "claude-opus-5-5"


@dataclass
class LearningCfg:
    enabled: bool = True
    optimize_every_hours: float = 24.0
    train_days: int = 60
    test_days: int = 20
    min_improvement: float = 0.10        # new params must beat current by this (score units)
    min_test_trades: int = 5
    min_wf_efficiency: float = 0.3       # test score / train score; lower = likely overfit
    post_mortem: bool = True             # Claude writes a lesson after each closed trade
    auto_adopt: bool = True              # optimizer may switch live params (False = leaderboard only)
    cf_horizon_bars: int = 120           # longest a paper-traded vetoed/unselected signal stays open
    max_lessons: int = 25


@dataclass
class CrashReboundCfg:
    """Paper-only experiment, see experiments.py."""
    enabled: bool = True
    drop_pct: float = 8.0
    lookback_h: int = 4
    hold_h: int = 24
    min_volume_usd: float = 5_000
    max_spread_pct: float = 1.0
    # gate for "ready to trade": pre-registered before any shadow result was seen
    gate_min_trades: int = 30
    gate_min_days: int = 10
    gate_min_day_avg_pct: float = 1.0
    gate_min_t: float = 2.0


@dataclass
class GapReboundCfg:
    """Paper-only experiment, see experiments.py."""
    enabled: bool = True
    gap_pct: float = 2.0                 # this much below the usual Wallex-vs-Binance gap
    lookback_h: int = 72                 # "usual" = median of the last N hourly gaps
    exit_dev_pct: float = 0.25           # gap counts as normal again within this distance
    max_hold_h: int = 24
    min_volume_usd: float = 5_000
    max_spread_pct: float = 1.0
    # gate, fixed before any paper result was seen (edge per trade is smaller than crash_rebound's)
    gate_min_trades: int = 40
    gate_min_days: int = 15
    gate_min_day_avg_pct: float = 0.3
    gate_min_t: float = 2.0


@dataclass
class ExperimentsCfg:
    crash_rebound: CrashReboundCfg = field(default_factory=CrashReboundCfg)
    gap_rebound: GapReboundCfg = field(default_factory=GapReboundCfg)


@dataclass
class DerivLogCfg:
    """Record public Binance futures statistics and sentiment data (see derivlog.py). No trading use."""
    enabled: bool = False
    path: str = "data/derivlog.db"
    max_symbols: int = 40


@dataclass
class EventsCfg:
    """Event blocks (see blocks.py). enabled = collect and log; enforce = actually block entries and
    close satellite positions on delisting / monitoring-tag / hack blocks."""
    enabled: bool = False
    enforce: bool = False
    path: str = "data/events.db"         # one file for every agent: these events are global
    refresh_hours: float = 6.0
    min_history_bars: int = 0            # skip coins with fewer daily bars than this (0 = off)


@dataclass
class RatesCfg:
    nerkh_enabled: bool = True           # uses NERKH_API_TOKEN from .env when present
    nerkh_max_calls_per_day: int = 6     # hard limit, shared by every process (data/shared.db)


@dataclass
class DashboardCfg:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass
class Config:
    mode: str = "paper"                  # paper | live
    exchange: ExchangeCfg = field(default_factory=ExchangeCfg)
    symbols: list = field(default_factory=lambda: ["BTCTMN"])
    timeframe: str = "1h"
    lookback_bars: int = 400
    poll_seconds: float = 30.0
    strategy: StrategyCfg = field(default_factory=StrategyCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    execution: ExecutionCfg = field(default_factory=ExecutionCfg)
    review: ReviewCfg = field(default_factory=ReviewCfg)
    llm: LLMCfg = field(default_factory=LLMCfg)
    portfolio: PortfolioCfg = field(default_factory=PortfolioCfg)
    universe: UniverseCfg = field(default_factory=UniverseCfg)
    core: CoreCfg = field(default_factory=CoreCfg)
    sweep: SweepCfg = field(default_factory=SweepCfg)
    signals: SignalsCfg = field(default_factory=SignalsCfg)
    learning: LearningCfg = field(default_factory=LearningCfg)
    experiments: ExperimentsCfg = field(default_factory=ExperimentsCfg)
    derivlog: DerivLogCfg = field(default_factory=DerivLogCfg)
    events: EventsCfg = field(default_factory=EventsCfg)
    dashboard: DashboardCfg = field(default_factory=DashboardCfg)
    rates: RatesCfg = field(default_factory=RatesCfg)
    paper_starting_quote: float = 100_000_000
    paper_starting_balances: dict = field(default_factory=dict)  # e.g. {BTC: 0.0025, USDT: 7.7, TMN: 6607}
    data_dir: str = "data"

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir) / self.mode
        p.mkdir(parents=True, exist_ok=True)
        return p

    def to_dict(self) -> dict:
        return asdict(self)


def _build(cls, raw: dict | None):
    raw = raw or {}
    kwargs: dict[str, Any] = {}
    known = {f.name: f for f in fields(cls)}
    for k, v in raw.items():
        if k not in known:
            raise ValueError(f"unknown config key '{k}' in {cls.__name__}")
        default = known[k].default_factory() if callable(known[k].default_factory) else None  # type: ignore[misc]
        if is_dataclass(default) and isinstance(v, dict):
            kwargs[k] = _build(type(default), v)
        else:
            kwargs[k] = v
    return cls(**kwargs)


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: str | Path | None) -> Config:
    load_dotenv()
    raw = {}
    if path and Path(path).exists():
        raw = yaml.safe_load(Path(path).read_text()) or {}
    cfg = _build(Config, raw)
    if cfg.mode not in ("paper", "live"):
        raise ValueError("mode must be 'paper' or 'live'")
    if cfg.core.enabled:
        total = sum(cfg.core.assets.values()) + cfg.core.satellite_max_pct / 100
        if total > 1.0001:
            raise ValueError(f"core weights + satellite_max_pct exceed 100% ({total:.0%})")
    if cfg.llm.backend not in ("auto", "subscription", "api"):
        raise ValueError("llm.backend must be auto, subscription or api")
    if cfg.review.on_error not in ("reject", "approve"):
        raise ValueError("review.on_error must be 'reject' or 'approve'")
    return cfg
