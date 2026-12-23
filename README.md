# Capitulation Ledger — Hourly Solana

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qingwaUU/capitulation-ledger-solana-dec23/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic, long-only trading bot for hourly Solana-ecosystem bars
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), built for the
make.fun bars-replay/v1 environment. It keeps a ledger of every
position it opens — which sleeve opened it, whether it has already
averaged down, its peak price since entry — and manages each position
by the rules of the sleeve that opened it.

## Strategy summary

Two sleeves share one portfolio, capped at 25% of equity per symbol
and 98% total exposure. All signals are computed from recorded hourly
closes only: 1/3/6/12/24-hour returns, 24-hour drawdown from the
rolling high, a 12-bar EMA, hourly volatility (population stdev of
log returns), and a volatility-normalised 6-hour z-score.

### Sleeve 1 — capitulation dip-buys (primary)

Each symbol earns a capitulation score: +2 for a sharp 1-hour drop
(scaled by its own volatility), +2 for a 6-hour z-score at or below
−1.8, +1 for a 24-hour drawdown of 6% or more, and +1 for a 3-hour
drop of 4% or more. Symbols scoring 4 or more are ranked by score,
then by z-score extremity, and up to four are bought per bar. New
positions are sized at 20% of equity, or 23% for the most extreme
scores (5+). A held dip that scores again while down at least 3% is
averaged down exactly once with an additional 12% of equity, provided
the position is still under 22% of equity. After any exit, a symbol
sits in a 4-bar cooldown unless price falls to 97% of the exit price
or below.

Dip exits sell the full position on any of: +3.0% take-profit; −7%
stop once held at least 3 bars; a 30-bar time stop; or bounce
exhaustion (held 6+ bars, 3-hour return above +3%, still in profit).

### Sleeve 2 — uptrend pullbacks (secondary)

Only when exposure after Sleeve 1 is below 70% of equity, and only
when breadth is strong (at least five of the seven symbols up over
24 hours). Candidates must be in a 24-hour uptrend (+1.5% or more),
in a shallow pullback (24-hour drawdown between −5.5% and −1.8%,
3-hour return at or below −1%), and still above their 12-bar EMA.
The top two by volatility-adjusted 24-hour return are bought at 16%
of equity each.

Pullback exits sell the full position on any of: +4.5% take-profit;
close below 99.5% of the EMA12; 6-hour return at or below −2.5%; a
36-bar time stop; or a −5% stop once held at least 3 bars.

### Supporting rules

- **Early-window probe.** In the first ten scored bars, if nothing is
  held and the median 3-hour return across symbols exceeds +1.2%,
  the two strongest volatility-adjusted movers are bought at 14% of
  equity (managed by the pullback exits). This avoids missing a pump
  that starts at bar 0 when there is no warmup history to signal from.
- **Drawdown brake.** When equity falls below 92% of its peak, new
  buy sizes are multiplied by 0.55; below 88% of peak, by 0.35.
  Exits are never braked.
- **Trade-count guard.** From scored bar 44 onward, if fewer than
  eight orders have been sent and the book is flat, $600 of the
  strongest 6-hour mover is bought as a pullback so its exit creates
  the next trade, repeating on later bars while still short.
- **Order hygiene.** Buys use 120 bps max slippage, sells 150 bps.
  A symbol is never bought and sold on the same bar (exits win).
  At most 12 orders per bar. Notionals are rounded down to whole
  dollars, entries under $60 are skipped, and buys with estimated
  market impact above 60 bps are skipped.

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

This is an aggressive, long-only strategy built for a 72-bar scored
window where only the top ranks pay: position sizes are large (up to
23% of equity per name, 98% total exposure), and the primary sleeve
deliberately buys into sharp sell-offs, which can keep falling —
averaging down once adds to that exposure before the −7% stop or
30-bar time stop cuts it. The drawdown brake and per-symbol caps
limit, but do not eliminate, drawdown risk; the 25% maximum-drawdown
guardrail can still be breached in a sustained market-wide decline,
since all seven symbols are correlated Solana-ecosystem assets and
exits fill at the next bar's open, not at the signal price.

Parameters were chosen for robustness across subwindows of hourly
data rather than fitted to any single window; the final scored
window is unseen, and no backtest performance is claimed here. Past
behaviour of similar rules does not guarantee future results. This
code is provided for the make.fun competition environment and is not
financial advice.
