# Confirmed Capitulation + Scale-Out Ledger — Hourly Solana

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic, long-only trading bot for hourly Solana-ecosystem bars
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), built for the
make.fun bars-replay/v1 environment and designed for a short scored
window that may start cold, with no warm-up history. It buys only
capitulation — there is deliberately no momentum sleeve, because
chasing 12-hour strength at cap weight buys local tops and starves
the capitulation entries that actually pay.

## Strategy summary

### Bounce-confirmed capitulation entry

A deep drop alone is not a buy signal. Entry requires both:

- **Capitulation:** down 5%+ over 24 hours, or 8%+ below the 24-hour
  high, bought at 24.5% of equity (effectively the 25% per-symbol cap).
- **Confirmation:** the latest hour has stabilised (down at most
  0.4%). Waiting for stabilisation after a washout gives up a slice
  of the bounce in exchange for not catching the knife mid-fall; a
  fully green hour proved too strict in local replay.

Candidates are ranked by excess drop — how far a name fell beyond the
median name's 24-hour return, plus its drawdown from the 24-hour
high — preferring idiosyncratic capitulation over market-wide beta
sell-offs where everything falls together and bounces weakest. At
most four names are held.

### Cold start

Before a 24-hour return exists, cold-start scales apply, still
requiring a stabilised latest hour: down 2%+ over 6 hours buys cap
size immediately (a 72-bar window cannot wait for history), down 3%+
over 12 hours buys half size (12.25% of equity). A held name that
still qualifies is topped up toward its tier weight, so a half
position grows to cap weight when a 24-hour deep washout confirms.

### Scale-out exits

Exits bank profit in stages instead of all-or-nothing:

- **Scale out:** at +3.5% unrealised PnL, half the position is sold,
  once. The remainder keeps riding.
- **Trail:** once the peak is +5% over entry, a 2.5% fall from that
  peak closes the remainder.
- **Take profit:** +7% closes everything.
- **Thesis complete:** if the 24-hour return has recovered above -1%
  and the position is green, it closes — the washout has mean-reverted.
- **Brakes:** a 6.5% stop once held at least 3 bars (tight stops
  whipsaw out of washout bounces), and an 18-bar time
  stop. After a full exit a symbol cools down for 2 bars.

### Trade-count guard

From scored bar 36 on, if fewer than eight orders have been sent, the
two deepest 6-hour dips are bought in $900 probe size so the >= 8
trades guardrail is met even in a quiet window. Dips, never strength.

### Order hygiene

Buys and sells use 150 bps max slippage; buys with estimated market
impact above 80 bps are skipped. Total exposure is capped at 98.5%
of equity, at most four names and 12 orders per bar, notionals are
rounded down to whole dollars, and entries under $60 are skipped. A
symbol being sold is never bought on the same bar.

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
keep falling — bounce confirmation, the 6.5% stop and the time stop
are the only brakes, and exits fill at the next bar's open, not at
the signal price. A stabilised hour can also be a dead-cat
pause inside a longer decline. All seven symbols are correlated
Solana-ecosystem assets, so a market-wide decline can hit every
position at once and the 25% maximum-drawdown guardrail can still
be breached. This code is provided for the make.fun competition
environment and is not financial advice.
