# Research log: every idea tried, and what happened

One line per idea, including the failures. The point of this file is honesty about how many
things were tried: with enough attempts, some will look good by luck. A new idea goes live only
after it passes a rule written down **before** the test, or a paper experiment with a gate.

Costs assumed unless stated: 0.3% per side (fee + spread). "Both halves" = the result holds in the
first and the second half of the sample separately. Coin lists are today's listed coins, so every
backtest is biased upward (dead coins are missing).

## Live rules (passed)

| Date | Idea | Evidence | Status |
|---|---|---|---|
| 2026-12-01 | BTC + gold held only above the 100-day average, cash in USDT | 30 settings, 2020-2026: 24-37%/yr, both halves | live (core) |
| 2026-12-01 | Daily Donchian 20/10 breakout, 2-ATR stop, 3-ATR trail | profit factor > 1 on 8 of 8 assets at 0.13% and 0.30% fees | live (satellite, Wallex) |
| 2026-12-02 | Remove the 2.5R take-profit | +0.08R -> +0.19R per trade, both halves | live |
| 2026-12-02 | Universe down to >= $2k/day and <= 1% spread | tier B about as good as tier A; thinner tier loses | live (Wallex) |
| 2026-12-04 | Add a 60/30 breakout sleeve next to 20/10 | 83 coins, 2020-2026, exposure cap 50%: 20/10 alone +46.8%/yr (105.7 / 4.4 by half), 20/10 + 60/30 at 1% risk each +52.6%/yr (116.7 / 7.0), deeper drawdown (-43% vs -40%). Pass rule: better average R and return in both halves | live as Wallex 20/10 + Nobitex 60/30 |

## Paper experiments (running, gate not reached)

| Since | Idea | Gate | Note |
|---|---|---|---|
| 2026-12-02 | Crash rebound: buy after -8% in 4 hours, sell 24 h later | 30 trades, 10 days, avg >= 1%, t >= 2 | outside evidence supports BTC and majors only |
| 2026-12-02 | Gap rebound: buy when Wallex is 2% cheaper than usual vs Binance | 40 trades, 15 days, avg >= 0.3%, t >= 2 | |
| 2026-12-04 | Claude's veto: vetoed signals paper-traded with live exits and fees | 30 vetoed + 30 approved; vetoed must do worse | a failed gate is reported, never auto-applied |
| 2026-12-04 | Event blocks (Binance monitoring tag, delisting, new listing, manual unlock/hack) | enforced on both agents since 2026-12-04 (owner approved); block-only | |
| 2026-12-04 | Lead-lag: buy on Nobitex 2 s after Binance jumps >= 1% in 60 s while Nobitex lagged; sell at the bid 15 min later (seconds-level recorder, real bid/ask) | 40 trades, 10 days, day-avg >= 0.3%, t >= 2, positive without the 3 best coins | separate keyless process; minute-data pre-study suggested it only works within seconds |
| 2026-12-04 | Alt breadth (share of followed coins above their 50-day average) | recorded with every entry decision; review after ~30 real trades | own backtest: breakouts +6.4%/trade when breadth < 50%, -3.3% when >= 50% (7 variants tried, no outside support) |

## Rejected

| Date | Idea | Result |
|---|---|---|
| 2026-12-01 | 4h Donchian breakout | -15% to -44% in dollars over 5 years; fees eat it |
| 2026-12-01 | Triangular arbitrage on Wallex | 0 of 40 loops profitable after fees |
| 2026-12-01 | RSI-2 dip buying | negative after fees |
| 2026-12-01 | Cross-sectional momentum | 2021 only; negative 2025-26 |
| 2026-12-01 | Market making | fees too high, no rebates |
| 2026-12-02 | Intraday rules (several) | all lose after fees |
| 2026-12-02 | Broader core (more coins than BTC + gold) | lower Sharpe; coins move together |
| 2026-12-02 | Long/short trend via margin | BTC 53% -> 30%/yr, gold 12.8% -> -3.9%; interest ~34%/yr |
| 2026-12-03 | Pre-jump signs on hourly bars: volume spike with quiet price, squeeze, squeeze + breakout, strength vs BTC, 30-day high, two combinations | strength / 30-day high find jumps 4x more often but lose money (they predict size, not direction); squeeze + breakout +0.82% came from 5 coins |
| 2026-12-03 | Daily momentum burst (+4% day on rising volume after quiet days) | +0.7% per 5 days, median negative, t = 0.85 |
| 2026-12-03 | Buy Nobitex one minute after a Binance 1-minute jump | -0.1% to -0.5% net in all six variants (same-minute entry looked positive but used last-trade prices; needs a seconds-level recorder) |
| 2026-12-03 | Alt breadth above 200-day average as a gate | sign flips between halves |
| 2026-12-03 | BTC-above-100-day gate on alt breakouts | sign flips between halves |
| 2026-12-04 | Breakout lookback 10/5 | worse than 20/10 everywhere (+21%/yr vs +46.8%) |
| 2026-12-04 | Three-way ensemble 10 + 20 + 60 | worse than 20/10 alone; the 10-day sleeve drags |
| 2026-12-04 | Lookbacks 40/20, 60/30, 100/50 as a replacement for 20/10 | higher R per trade and steadier second half, but lower return in the first half: fails "both halves" as a replacement |
| 2026-12-04 | Skip coins in the top third of 30-day variance | fails: return falls 46.8% -> 31.8%/yr; those coins made the big bull-market gains |
| 2026-12-04 | Skip coins in the top third of upside variance | fails the same way (28.8%/yr) |
| 2026-12-04 | Skip coins with both a big run-up and a big drawdown in the last quarter | no gain in the second half, slightly lower return (45.0% vs 46.8%) |
| 2026-12-06 | Short breakouts (mirror of the live rule) on Tabdeal's futures-style market, 94 coins, 2020-2026, 0.10% fee + measured spread, 10%/yr holding charge assumed | fails: average R -0.03 / +0.04 by half, -0.01 without the 5 best coins; short-only return about 0%/yr. Long + short beats long-only in the second half only (42% vs 28%/yr), not the first (68% vs 74%). Shorts earn in 2022 and 2026 and lose in every rising year |
| 2026-12-06 | Core BTC + gold as long/short instead of long/cash (Tabdeal costs) | fails: at a 10%/yr holding charge +25.0%/yr, Sharpe 0.91 vs long/cash on spot +27.6%, Sharpe 1.26. Shorting gold loses outright; shorting BTC adds return in falling years and gives it back in rising ones |
| 2026-12-06 | Oil, silver, copper, natural gas as extra trend assets (100-day average, long/cash, 2010-2026, front-month futures not adjusted for rolls) | fails: the trend rule loses on all four (-2% to -18%/yr at a 10% holding charge) and lowers the core's Sharpe in both halves (1.06 -> 0.91) |
| 2026-12-06 | Move the long-only breakout book to Tabdeal for lower costs | not adopted: +48.5% -> +54.5%/yr if Tabdeal charges nothing to hold a position, but the gain is gone at a 10%/yr holding charge and the charge is undocumented. For the core, which holds for months, any holding charge is a pure loss against spot |

Leverage on the core (same test, no pass rule): 2x roughly doubles both return and drawdown
(+56%/yr, -42% drawdown, worst day -13.5% with no holding charge; +43%/yr at a 10% charge). The
ratio of return to risk does not change.

Count so far: about 54 distinct variants tried, 5 adopted. Scripts for the 2026-12-03/04 tests are
kept outside the repository; the literature survey behind them is summarised in the agent's notes.
