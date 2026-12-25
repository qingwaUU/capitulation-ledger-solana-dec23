# Washout Cap Ledger — Hourly Solana

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic, long-only trading bot for hourly Solana-ecosystem bars
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), built for the
make.fun bars-replay/v1 environment.

## Strategy summary

### Primary sleeve — 24h washout, bought to the cap

When a symbol is down at least 5% over 24 hours, it is a capitulation
candidate. Candidates are ranked by 24h return plus 24h drawdown
(deepest washout first) and bought at 24.5% of equity — effectively
the 25% per-symbol weight cap, so four names fill the book. A held
washout name that still qualifies and has drifted below 23.5% of
equity is topped back up to the cap. Exits sell the full position on
any of: +9% take-profit; a trailing give-back (peak at least +4%
over entry, then a 5% fall from that peak); an 8% stop once held at
least 3 bars; or a 24-bar time stop. After an exit a symbol cools
down for 2 bars.

### Secondary sleeves — only when no washout is on offer

These run only while no symbol is down 4.5%+ over 24h and the bot has
barely traded yet, so they can never block a cap-sized capitulation
entry:

- **Mild dip:** down 3%+ over 24h and 1.5%+ over 12h but no longer
  falling on the latest hour; two names at 12% of equity, +4%
  take-profit, 5% stop, 18-bar time stop. A mild position that
  deepens into a full washout is upgraded and topped up to the cap.
- **Trend:** up 4%+ over 24h, above the 12-bar EMA and still rising
  over 6h, while exposure is under 30%; two names at 12% of equity,
  +5% take-profit, 4.5% stop, 24-bar time stop.

### Trade-count guard

From scored bar 36 on, if fewer than eight orders have been sent, the
strongest 6-hour movers are bought in $900 probe size so the
>= 8 trades guardrail is met even in a quiet window.

### Order hygiene

Buys and sells use 150 bps max slippage; buys with estimated market
impact above 80 bps are skipped. Total exposure is capped at 98.5%
of equity, at most 12 orders are sent per bar, notionals are rounded
down to whole dollars, and entries under $60 are skipped. A symbol
being sold is never bought on the same bar.

## How it runs

The bot targets the make.fun bars-replay/v1 protocol: the vendored
SDK in `vendor/makefun_bars.py` feeds hourly bar batches to the
`on_batch(state, batch)` callback in `main.py` and executes the
returned orders at the next bar's open (10 bps fee, 5 bps slippage,
plus market impact; sells do not fund same-reply buys). Warmup bars
are recorded into history but never traded.

```sh
python3 main.py
```

Python 3.13, standard library only — no third-party dependencies.
The strategy is fully deterministic: no clock, no environment, no
randomness, symbols always iterated in a fixed sorted order, and
every decision derived from recorded bar history alone, so replays
reproduce exactly.

## Risk notes

This is an aggressive, long-only strategy: the primary sleeve buys
into sharp 24-hour sell-offs at maximum permitted size, and those
sell-offs can keep falling — the 8% stop and 24-bar time stop are
the only brakes, and exits fill at the next bar's open, not at the
signal price. All seven symbols are correlated Solana-ecosystem
assets, so a market-wide decline can hit every position at once and
the 25% maximum-drawdown guardrail can still be breached. This code
is provided for the make.fun competition environment and is not
financial advice.
