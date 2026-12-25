# Breadth-Gated Dual-Sleeve Ledger — Hourly Solana

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic, long-only trading bot for hourly Solana-ecosystem bars
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), built for the
make.fun bars-replay/v1 environment and designed for a short scored
window that may start cold, with no warm-up history. Two sleeves share
one book, gated by market breadth.

## Strategy summary

### Washout sleeve: buy capitulation, tiered

The entry signal adapts to how much history exists, so the bot can
trade from bar 6 instead of waiting a full day for a 24-hour return.
Every scale requires the latest hour to have stopped falling (down
at most 0.5%), which keeps entries out of the steepest part of a
falling knife:

- **Bars 6-11:** down 2%+ over 6 hours, bought at 12.25% of equity
  (half of cap weight).
- **Bars 12-23:** down 3%+ over 12 hours, half size.
- **Bar 24+:** down 3.5%+ over 24 hours buys half size; down 6%+
  (deep capitulation) buys 24.5% of equity, effectively the 25%
  per-symbol weight cap. Candidates are ranked deepest-first by 24h
  return plus 24h drawdown.

A held name that still qualifies is topped back up toward its tier
weight, so a half-size entry grows into a full position if the
washout deepens.

### Momentum sleeve: ride a broad uptrend instead of sitting in cash

A dip-only book forfeits a rising window and cannot beat buy-and-hold
there. When breadth is risk-on — median 12h return above +0.3% and at
least five of seven names positive over 12h — idle cash buys the
strongest 12h names (ranked by volatility-adjusted strength, each up
at least +1.5% over 12h and not falling more than 1% in the latest
hour) at cap weight. Washout buys always take priority; momentum only
fills the remaining book, up to five names held in total.

### Sleeve-aware exits

Washout positions rotate fast: +4.5% take-profit, a trailing
give-back (peak at least +3% over entry, then a 2.5% fall from that
peak), or a 12-bar time stop. Momentum positions ride longer: +8%
take-profit, trail armed at +5% with a 3% give-back, a 24-bar time
stop, and an exit when the 12h trend turns negative. Both sleeves
share a 5.5% stop once held at least 3 bars. After an exit a symbol
cools down for 1 bar.

### Trade-count guard

From scored bar 36 on, if fewer than eight orders have been sent,
the two strongest 6-hour movers are bought in $900 probe size so the
>= 8 trades guardrail is met even in a quiet window.

### Order hygiene

Buys and sells use 150 bps max slippage; buys with estimated market
impact above 80 bps are skipped. Total exposure is capped at 98.5%
of equity, at most five names and 12 orders per bar, notionals are
rounded down to whole dollars, and entries under $60 are skipped.
A symbol being sold is never bought on the same bar.

## How it runs

The bot targets the make.fun bars-replay/v1 protocol: the vendored
SDK in `vendor/makefun_bars.py` feeds hourly bar batches to the
`on_batch(state, batch)` callback in `main.py` and executes the
returned orders at the next bar's open (10 bps fee, 5 bps slippage,
plus market impact; sells do not fund same-reply buys). Warmup bars,
when present, are recorded into history but never traded.

```sh
python3 main.py
```

Python 3.13, standard library only — no third-party dependencies.
The strategy is fully deterministic: no clock, no environment, no
randomness, symbols always iterated in a fixed sorted order, and
every decision derived from recorded bar history alone, so replays
reproduce exactly.

## Risk notes

This is an aggressive, long-only strategy: it buys into sharp
sell-offs at up to maximum permitted size, and those sell-offs can
keep falling — the stabilisation filter, 5.5% stop and time stops
are the only brakes, and exits fill at the next bar's open, not at
the signal price. The momentum sleeve can buy local tops when a
broad rally reverses. All seven symbols are correlated
Solana-ecosystem assets, so a market-wide decline can hit every
position at once and the 25% maximum-drawdown guardrail can still
be breached. This code is provided for the make.fun competition
environment and is not financial advice.
