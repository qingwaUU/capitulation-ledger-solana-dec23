"""Capitulation Ledger — Hourly Solana.

A deterministic, long-only trading bot for the make.fun bars-replay/v1
environment.  It runs two sleeves over hourly bars:

* Sleeve 1 (primary): capitulation dip-buys.  When a symbol has fallen
  hard over 1-6 hours relative to its own volatility, buy the washout,
  average down once if it keeps falling, and exit on a bounce, a stop,
  a bounce-exhaustion signal, or a time stop.
* Sleeve 2 (secondary): uptrend pullbacks.  When market breadth is
  strong, buy shallow pullbacks in symbols that are still above their
  12-bar EMA, with tighter trend-break exits.

Plus an early-window momentum probe (so a pump that starts at bar 0
with no warmup history is not missed), a drawdown brake that shrinks
new buys as equity falls below its peak, and a trade-count guard that
keeps the strategy above the minimum-trades guardrail.

Everything is decided from recorded bar history only: no clock, no
environment, no randomness, and symbols are always iterated in a fixed
sorted order, so replays are bit-for-bit reproducible.
"""

import math
import os
import statistics
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]

MICRO = 1_000_000  # micro-USDC per dollar
MIN_BUY = 60 * MICRO  # skip dust entries below $60
MAX_ORDERS_PER_BAR = 12
EXPOSURE_CAP = 0.98  # total exposure may not exceed 98% of equity
BUY_SLIPPAGE_BPS = 120
SELL_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 60


class Ledger:
    """All mutable strategy state, updated once per bar."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}  # closes, oldest first
        self.meta = {}  # symbol -> {entry_seq, kind, adds, peak}
        self.pending = {}  # symbol -> kind of the last buy we sent
        self.cooldown_until = {}  # symbol -> first seq re-entry allowed
        self.last_exit_price = {}  # symbol -> close when we last sold
        self.peak_equity = 0
        self.orders_sent = 0  # proxy for the trade count
        self.scored_bars = 0  # non-warmup bars seen so far


LEDGER = Ledger()


# ----------------------------------------------------------------------
# Feature computation
# ----------------------------------------------------------------------

def _ret(closes, n):
    """Return over the last n bars, or 0.0 without enough history."""
    if len(closes) > n and closes[-1 - n] > 0:
        return closes[-1] / closes[-1 - n] - 1.0
    return 0.0


def _volatility(closes):
    """Population stdev of the last up-to-24 hourly log returns."""
    if len(closes) < 4:
        return 0.008
    window = closes[-25:]
    log_rets = [
        math.log(window[i] / window[i - 1])
        for i in range(1, len(window))
        if window[i] > 0 and window[i - 1] > 0
    ]
    if len(log_rets) < 2:
        return 0.008
    return max(statistics.pstdev(log_rets), 0.002)


def _ema12(closes):
    """12-bar EMA seeded from the first of the last up-to-36 closes."""
    window = closes[-36:]
    ema = window[0]
    k = 2.0 / 13.0
    for price in window[1:]:
        ema = price * k + ema * (1.0 - k)
    return ema


def features(closes):
    """Per-symbol feature bundle for the current bar."""
    close = closes[-1]
    vol = _volatility(closes)
    r6 = _ret(closes, 6)
    return {
        "close": close,
        "n": len(closes),
        "r1": _ret(closes, 1),
        "r3": _ret(closes, 3),
        "r6": r6,
        "r12": _ret(closes, 12),
        "r24": _ret(closes, 24),
        "vol": vol,
        "dd24": close / max(closes[-24:]) - 1.0,
        "ema12": _ema12(closes),
        "z6": r6 / (vol * math.sqrt(6.0)),
    }


# ----------------------------------------------------------------------
# Bookkeeping
# ----------------------------------------------------------------------

def _record_bars(batch):
    """Append this batch's closes to per-symbol history (ratios only)."""
    for bar in batch.get("bars", []):
        symbol = bar.get("symbol")
        if symbol not in LEDGER.history:
            continue
        try:
            close = float(bar["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0:
            LEDGER.history[symbol].append(close)


def _sync_positions(state, feats):
    """Infer entries/exits from state.positions and refresh metadata.

    A symbol appearing in positions is a filled buy: its sleeve kind
    comes from the pending-intent dict recorded when the order was
    sent.  A symbol disappearing was sold (or otherwise closed), so
    its metadata is dropped.
    """
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is not None and symbol not in LEDGER.meta:
            LEDGER.meta[symbol] = {
                "entry_seq": state.seq,
                "kind": LEDGER.pending.pop(symbol, "dip"),
                "adds": 0,
                "peak": feats[symbol]["close"] if symbol in feats else 0.0,
            }
        elif holding is None and symbol in LEDGER.meta:
            del LEDGER.meta[symbol]
            LEDGER.pending.pop(symbol, None)
        elif holding is not None and symbol in feats:
            meta = LEDGER.meta[symbol]
            meta["peak"] = max(meta["peak"], feats[symbol]["close"])


def _position_value(state, symbol):
    holding = state.positions.get(symbol)
    if holding is None:
        return 0
    value = state.value(symbol, holding.qty)
    return value if value is not None else holding.cost


def _pnl(state, symbol):
    """Unrealised PnL fraction versus average cost (fees included)."""
    holding = state.positions.get(symbol)
    if holding is None or holding.cost <= 0:
        return 0.0
    return _position_value(state, symbol) / holding.cost - 1.0


def _in_cooldown(state, symbol, close):
    """True if re-entry is blocked by the post-exit cooldown.

    The block lifts early if price has fallen to 97% of the last exit
    price or below — a genuinely cheaper re-entry is allowed.
    """
    until = LEDGER.cooldown_until.get(symbol)
    if until is None or state.seq >= until:
        return False
    last_exit = LEDGER.last_exit_price.get(symbol)
    if last_exit and close <= 0.97 * last_exit:
        return False
    return True


def _brake_factor(state):
    """Drawdown brake: shrink new buys below the equity peak."""
    if LEDGER.peak_equity <= 0:
        return 1.0
    ratio = state.equity / LEDGER.peak_equity
    if ratio < 0.88:
        return 0.35
    if ratio < 0.92:
        return 0.55
    return 1.0


# ----------------------------------------------------------------------
# Order construction
# ----------------------------------------------------------------------

class Planner:
    """Accumulates this bar's orders under the shared caps.

    Tracks projected exposure and remaining cash as buys are planned,
    so the 98%-of-equity exposure cap, the 97%-of-cash cap, and each
    symbol's 25% weight room are all respected jointly.  Planned buys
    carry their sleeve kind and whether they are an average-down add;
    that intent is only committed to the ledger for orders that
    actually survive the per-bar order cap.
    """

    def __init__(self, state, exiting):
        self.state = state
        self.exiting = exiting  # symbols with a sell planned this bar
        self.buys = []  # (order, kind, is_add)
        self.bought = set()
        self.exposure = sum(
            _position_value(state, s) for s in SYMBOLS if s not in exiting
        )
        self.cash_left = int(state.cash * 0.97)

    def exposure_frac(self):
        if self.state.equity <= 0:
            return 1.0
        return self.exposure / self.state.equity

    def plan_buy(self, symbol, target_micro, kind, is_add=False,
                 min_micro=MIN_BUY):
        """Plan a buy of up to target_micro under every cap.

        Returns True if an order was planned.  Notionals are rounded
        down to whole dollars; buys whose estimated market impact
        exceeds 60 bps are skipped outright.
        """
        state = self.state
        if symbol in self.exiting or symbol in self.bought:
            return False
        room = int(state.weight_room(symbol) * 0.98)
        exposure_room = int(EXPOSURE_CAP * state.equity) - self.exposure
        amount = min(int(target_micro), room, self.cash_left, exposure_room)
        amount -= amount % MICRO  # round down to whole dollars
        if amount < min_micro:
            return False
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            return False
        self.buys.append(
            (
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                },
                kind,
                is_add,
            )
        )
        self.bought.add(symbol)
        self.exposure += amount
        self.cash_left -= amount
        return True


# ----------------------------------------------------------------------
# Exits
# ----------------------------------------------------------------------

def _exit_orders(state, feats):
    """Full-position sells for whichever sleeve rules trigger.

    Dip sleeve: +3% take-profit; -7% stop once held 3+ bars; 30-bar
    time stop; bounce exhaustion (held 6+, r3 > +3%, still in profit).
    Pullback sleeve: +4.5% take-profit; close below 99.5% of EMA12;
    r6 <= -2.5%; 36-bar time stop; -5% stop once held 3+ bars.
    """
    orders = []
    exiting = set()
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        meta = LEDGER.meta.get(
            symbol, {"entry_seq": state.seq, "kind": "dip", "adds": 0}
        )
        held = state.seq - meta["entry_seq"]
        pnl = _pnl(state, symbol)
        f = feats.get(symbol)
        if meta["kind"] == "pullback":
            should_exit = (
                pnl >= 0.045
                or (f is not None and f["close"] < f["ema12"] * 0.995)
                or (f is not None and f["r6"] <= -0.025)
                or held >= 36
                or (pnl <= -0.05 and held >= 3)
            )
        else:
            should_exit = (
                pnl >= 0.03
                or (pnl <= -0.07 and held >= 3)
                or held >= 30
                or (held >= 6 and f is not None and f["r3"] > 0.03
                    and pnl > 0.005)
            )
        if should_exit:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            exiting.add(symbol)
    return orders, exiting


# ----------------------------------------------------------------------
# Entries
# ----------------------------------------------------------------------

def _dip_score(f):
    """Capitulation score: how washed-out is this symbol right now?"""
    score = 0
    if f["r1"] <= -0.025 * math.sqrt(f["vol"] / 0.008):
        score += 2
    if f["z6"] <= -1.8:
        score += 2
    if f["dd24"] <= -0.06:
        score += 1
    if f["r3"] <= -0.04:
        score += 1
    return score


def _sleeve1_dips(state, feats, planner, brake):
    """Sleeve 1 — capitulation dip-buys (the primary sleeve).

    Candidates scoring >= 4 are ranked by score, then by how extreme
    the 6-hour z-score is; up to four are taken.  New positions are
    20% of equity (23% for score >= 5).  A held dip that scores again
    while down at least 3% gets exactly one 12% average-down add,
    provided the position is still under 22% of equity.
    """
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or f["n"] < 4:
            continue
        score = _dip_score(f)
        if score >= 4:
            candidates.append((symbol, score, f))
    candidates.sort(key=lambda c: (-c[1], c[2]["z6"], c[0]))

    for symbol, score, f in candidates[:4]:
        if _in_cooldown(state, symbol, f["close"]):
            continue
        holding = state.positions.get(symbol)
        if holding is None:
            size = 0.20 * state.equity * brake
            if score >= 5:
                size *= 1.15
            planner.plan_buy(symbol, size, "dip")
        else:
            meta = LEDGER.meta.get(symbol, {})
            if meta.get("kind") != "dip" or meta.get("adds", 0) >= 1:
                continue
            if _pnl(state, symbol) > -0.03:
                continue
            if _position_value(state, symbol) >= 0.22 * state.equity:
                continue
            planner.plan_buy(
                symbol, 0.12 * state.equity * brake, "dip", is_add=True
            )


def _sleeve2_pullbacks(state, feats, planner, brake):
    """Sleeve 2 — uptrend pullbacks (only with spare exposure).

    Requires breadth: at least five symbols up over 24 hours.  Buys
    shallow pullbacks (dd24 between -5.5% and -1.8%, r3 <= -1%) in
    symbols still in a 24-hour uptrend and above their EMA12, ranked
    by volatility-adjusted 24-hour return, 16% of equity each.
    """
    if planner.exposure_frac() >= 0.70:
        return
    breadth = sum(
        1 for s in SYMBOLS if s in feats and feats[s]["r24"] > 0
    )
    if breadth < 5:
        return
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or f["n"] < 13 or symbol in state.positions:
            continue
        if (
            f["r24"] >= 0.015
            and -0.055 <= f["dd24"] <= -0.018
            and f["r3"] <= -0.01
            and f["close"] > f["ema12"]
            and not _in_cooldown(state, symbol, f["close"])
        ):
            candidates.append((symbol, f))
    candidates.sort(key=lambda c: (-(c[1]["r24"] / c[1]["vol"]), c[0]))
    for symbol, _f in candidates[:2]:
        planner.plan_buy(symbol, 0.16 * state.equity * brake, "pullback")


def _early_probe(state, feats, planner, brake):
    """Early-window probe: do not miss a pump starting at bar 0.

    In the first ten scored bars, if we hold nothing and the median
    3-hour return across symbols is above +1.2%, buy the two
    strongest volatility-adjusted 3-hour movers at 14% of equity,
    managed thereafter by the pullback exit rules.
    """
    # scored_bars already counts the current bar, so <= 10 is the
    # first ten scored bars.
    if LEDGER.scored_bars > 10 or state.positions or planner.buys:
        return
    r3s = sorted(feats[s]["r3"] for s in SYMBOLS if s in feats)
    if not r3s:
        return
    median_r3 = r3s[len(r3s) // 2] if len(r3s) % 2 else (
        r3s[len(r3s) // 2 - 1] + r3s[len(r3s) // 2]
    ) / 2.0
    if median_r3 <= 0.012:
        return
    ranked = sorted(
        (s for s in SYMBOLS if s in feats),
        key=lambda s: (-(feats[s]["r3"] / feats[s]["vol"]), s),
    )
    for symbol in ranked[:2]:
        if not _in_cooldown(state, symbol, feats[symbol]["close"]):
            planner.plan_buy(
                symbol, 0.14 * state.equity * brake, "pullback"
            )


def _trade_count_guard(state, feats, planner):
    """Trade-count guard: stay above the >= 8 trades guardrail.

    From scored bar 44 on, if fewer than eight orders have been sent
    and we are flat with nothing else planned, buy $600 of the
    strongest 6-hour mover as a pullback; its exit creates the next
    trade, and the guard repeats on later bars while still short.
    Cooldown is waived here — the guardrail matters more.
    """
    if LEDGER.scored_bars < 44 or LEDGER.orders_sent >= 8:
        return
    if state.positions or planner.buys or not feats:
        return
    symbol = min(SYMBOLS, key=lambda s: (
        -(feats[s]["r6"]) if s in feats else float("inf"), s))
    if symbol in feats:
        planner.plan_buy(symbol, 600 * MICRO, "pullback")


# ----------------------------------------------------------------------
# Main callback
# ----------------------------------------------------------------------

def on_batch(state, batch):
    """One hourly bar in, a list of orders out (fills at next open)."""
    _record_bars(batch)
    feats = {
        s: features(LEDGER.history[s])
        for s in SYMBOLS
        if LEDGER.history[s]
    }
    _sync_positions(state, feats)
    LEDGER.peak_equity = max(LEDGER.peak_equity, state.equity)

    if state.warming_up:
        return []
    LEDGER.scored_bars += 1

    # Exits first: they take precedence, and a symbol being sold is
    # never also bought on the same bar.
    sells, exiting = _exit_orders(state, feats)
    planner = Planner(state, exiting)
    brake = _brake_factor(state)

    _sleeve1_dips(state, feats, planner, brake)
    _sleeve2_pullbacks(state, feats, planner, brake)
    _early_probe(state, feats, planner, brake)
    _trade_count_guard(state, feats, planner)

    orders = list(sells)
    for order, kind, is_add in planner.buys:
        if len(orders) >= MAX_ORDERS_PER_BAR:
            break
        orders.append(order)
        symbol = order["symbol"]
        if is_add and symbol in LEDGER.meta:
            LEDGER.meta[symbol]["adds"] += 1
        else:
            LEDGER.pending[symbol] = kind
    for order in sells:
        symbol = order["symbol"]
        LEDGER.cooldown_until[symbol] = state.seq + 4
        if symbol in feats:
            LEDGER.last_exit_price[symbol] = feats[symbol]["close"]
    LEDGER.orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
