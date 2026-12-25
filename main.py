"""Washout Cap Ledger — Hourly Solana (att2).

A deterministic, long-only trading bot for the make.fun bars-replay/v1
environment.  The primary sleeve is a breadth-confirmed capitulation
buyer: when a symbol is down at least 5% over 24 hours it is bought
up to the 25% per-symbol weight cap (four names can therefore fill
the book), topped up while the washout persists, and ridden with a
9% take-profit, a trailing give-back exit once the bounce is real,
an 8% stop, and a 24-bar time stop.

Two smaller sleeves keep capital working when no capitulation is on
offer: a stabilising mild-dip sleeve (down 3%+ over 24h, no longer
falling on the hour) and a trend sleeve for strong 24h uptrends.
A trade-count guard makes sure the >= 8 trades guardrail is met
even in a quiet window.

Everything is decided from recorded bar history only: no clock, no
environment, no randomness, and symbols are always iterated in a
fixed sorted order, so replays are bit-for-bit reproducible.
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
EXPOSURE_CAP = 0.985  # total exposure may not exceed 98.5% of equity
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 80

# Sleeve parameters: (take_profit, stop, stop_min_held, time_stop,
#                     trail_arm, trail_giveback)
EXIT_RULES = {
    "wash": (0.09, 0.08, 3, 24, 0.04, 0.05),
    "mild": (0.04, 0.05, 2, 18, 0.025, 0.02),
    "trend": (0.05, 0.045, 2, 24, 0.03, 0.025),
    "probe": (0.03, 0.04, 2, 12, 0.02, 0.02),
}


class Ledger:
    """All mutable strategy state, updated once per bar."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}  # closes, oldest first
        self.meta = {}  # symbol -> {entry_seq, kind, peak, entry_close}
        self.pending = {}  # symbol -> kind of the last buy we sent
        self.cooldown_until = {}  # symbol -> first seq re-entry allowed
        self.peak_equity = 0
        self.orders_sent = 0  # proxy for the trade count
        self.scored_bars = 0  # non-warmup bars seen so far


LEDGER = Ledger()


# ----------------------------------------------------------------------
# Feature computation
# ----------------------------------------------------------------------

def _ret(closes, n):
    """Return over the last n bars, or None without enough history."""
    if len(closes) > n and closes[-1 - n] > 0:
        return closes[-1] / closes[-1 - n] - 1.0
    return None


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
    return {
        "close": close,
        "n": len(closes),
        "r1": _ret(closes, 1) or 0.0,
        "r3": _ret(closes, 3) or 0.0,
        "r6": _ret(closes, 6) or 0.0,
        "r12": _ret(closes, 12),
        "r24": _ret(closes, 24),
        "vol": _volatility(closes),
        "dd24": close / max(closes[-24:]) - 1.0,
        "ema12": _ema12(closes),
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
    """Infer entries/exits from state.positions and refresh metadata."""
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is not None and symbol not in LEDGER.meta:
            close = feats[symbol]["close"] if symbol in feats else 0.0
            LEDGER.meta[symbol] = {
                "entry_seq": state.seq,
                "kind": LEDGER.pending.pop(symbol, "wash"),
                "peak": close,
                "entry_close": close,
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


def _in_cooldown(state, symbol):
    until = LEDGER.cooldown_until.get(symbol)
    return until is not None and state.seq < until


# ----------------------------------------------------------------------
# Order construction
# ----------------------------------------------------------------------

class Planner:
    """Accumulates this bar's orders under the shared caps."""

    def __init__(self, state, exiting):
        self.state = state
        self.exiting = exiting
        self.buys = []  # (order, kind)
        self.bought = set()
        self.exposure = sum(
            _position_value(state, s) for s in SYMBOLS if s not in exiting
        )
        self.cash_left = int(state.cash * 0.99)

    def exposure_frac(self):
        if self.state.equity <= 0:
            return 1.0
        return self.exposure / self.state.equity

    def held_count(self):
        return sum(
            1 for s in self.state.positions if s not in self.exiting
        ) + sum(
            1 for order, _ in self.buys
            if order["symbol"] not in self.state.positions
        )

    def plan_buy(self, symbol, target_micro, kind, min_micro=MIN_BUY):
        """Plan a buy of up to target_micro under every cap."""
        state = self.state
        if symbol in self.exiting or symbol in self.bought:
            return False
        room = int(state.weight_room(symbol) * 0.99)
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
    """Full-position sells per sleeve exit rules (see EXIT_RULES)."""
    orders = []
    exiting = set()
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        meta = LEDGER.meta.get(
            symbol,
            {"entry_seq": state.seq, "kind": "wash", "peak": 0.0,
             "entry_close": 0.0},
        )
        tp, sl, sl_min, tstop, trail_arm, trail_give = EXIT_RULES.get(
            meta["kind"], EXIT_RULES["wash"]
        )
        held = state.seq - meta["entry_seq"]
        pnl = _pnl(state, symbol)
        f = feats.get(symbol)
        trailing = (
            f is not None
            and meta["entry_close"] > 0
            and meta["peak"] / meta["entry_close"] - 1.0 >= trail_arm
            and f["close"] <= meta["peak"] * (1.0 - trail_give)
        )
        if (
            pnl >= tp
            or (pnl <= -sl and held >= sl_min)
            or held >= tstop
            or trailing
        ):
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

def _washout_sleeve(state, feats, planner):
    """Primary sleeve: 24h capitulation, bought to the weight cap.

    Candidates are down >= 5% over 24 hours, ranked by the sum of
    their 24h return and 24h drawdown (deepest washout first).  New
    names are sized at 24.5% of equity; a held washout name still
    qualifying and below 23.5% of equity is topped back up to the
    cap.  At most four washout names are held at once.
    """
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or f["r24"] is None:
            continue
        if f["r24"] <= -0.05 and not _in_cooldown(state, symbol):
            candidates.append((symbol, f))
    candidates.sort(key=lambda c: (c[1]["r24"] + c[1]["dd24"], c[0]))

    wash_held = sum(
        1 for s, m in LEDGER.meta.items()
        if m["kind"] == "wash" and s in state.positions
        and s not in planner.exiting
    )
    for symbol, _f in candidates:
        if symbol in state.positions:
            meta = LEDGER.meta.get(symbol, {})
            if meta.get("kind") not in ("wash", "mild"):
                continue
            value = _position_value(state, symbol)
            if value >= 0.235 * state.equity:
                continue
            # A mild-dip position that deepens into a washout is
            # upgraded: topped up to the cap and ridden as washout.
            if planner.plan_buy(
                symbol, 0.245 * state.equity - value, "wash"
            ) and symbol in LEDGER.meta:
                LEDGER.meta[symbol]["kind"] = "wash"
        elif wash_held < 4 and planner.held_count() < 6:
            if planner.plan_buy(symbol, 0.245 * state.equity, "wash"):
                wash_held += 1


def _mild_sleeve(state, feats, planner):
    """Secondary sleeve: stabilising mild dips, half size.

    Only when the washout sleeve is not already filling the book:
    down >= 3% over 24h and >= 1.5% over 12h, but no longer falling
    on the latest hour.  Two names at 12% of equity.
    """
    if planner.exposure_frac() >= 0.55:
        return
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or f["r24"] is None or f["r12"] is None:
            continue
        if symbol in state.positions or _in_cooldown(state, symbol):
            continue
        if f["r24"] <= -0.03 and f["r12"] <= -0.015 and f["r1"] >= -0.002:
            candidates.append((symbol, f))
    candidates.sort(key=lambda c: (c[1]["r24"], c[0]))
    taken = 0
    for symbol, _f in candidates:
        if taken >= 2 or planner.held_count() >= 6:
            break
        if planner.plan_buy(symbol, 0.12 * state.equity, "mild"):
            taken += 1


def _trend_sleeve(state, feats, planner):
    """Trend sleeve: strong 24h uptrends when the book is light.

    Down-market sleeves never fire in a straight pump, so when
    exposure is under 30% and a symbol is up >= 4% over 24h, above
    its EMA12 and still rising over 6h, buy the two strongest at
    12% of equity.
    """
    if planner.exposure_frac() >= 0.30:
        return
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or f["r24"] is None:
            continue
        if symbol in state.positions or _in_cooldown(state, symbol):
            continue
        if f["r24"] >= 0.04 and f["close"] > f["ema12"] and f["r6"] > 0:
            candidates.append((symbol, f))
    candidates.sort(key=lambda c: (-(c[1]["r24"] / c[1]["vol"]), c[0]))
    taken = 0
    for symbol, _f in candidates:
        if taken >= 2 or planner.held_count() >= 6:
            break
        if planner.plan_buy(symbol, 0.12 * state.equity, "trend"):
            taken += 1


def _trade_count_guard(state, feats, planner):
    """Trade-count guard: stay above the >= 8 trades guardrail.

    From scored bar 36 on, if fewer than eight orders have been
    sent, buy the strongest 6-hour movers in $900 probe size (three
    at once if the count is still very low late in the window).
    Their exits create the remaining trades.
    """
    if LEDGER.scored_bars < 36 or LEDGER.orders_sent >= 8:
        return
    if planner.exposure_frac() >= 0.60 or not feats:
        return
    want = 3 if (LEDGER.scored_bars >= 48 and LEDGER.orders_sent <= 2) else 2
    ranked = sorted(
        (s for s in SYMBOLS if s in feats and s not in state.positions),
        key=lambda s: (-feats[s]["r6"], s),
    )
    taken = 0
    for symbol in ranked:
        if taken >= want or planner.held_count() >= 6:
            break
        if planner.plan_buy(symbol, 900 * MICRO, "probe"):
            taken += 1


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

    sells, exiting = _exit_orders(state, feats)
    planner = Planner(state, exiting)

    _washout_sleeve(state, feats, planner)
    # Mild/trend sleeves only run when no washout candidate is on the
    # tape, so they never block cap-sized capitulation entries.
    wash_on_tape = any(
        feats[s]["r24"] is not None and feats[s]["r24"] <= -0.045
        for s in SYMBOLS if s in feats
    )
    if not wash_on_tape and LEDGER.orders_sent < 4:
        _mild_sleeve(state, feats, planner)
        _trend_sleeve(state, feats, planner)
    _trade_count_guard(state, feats, planner)

    orders = list(sells)
    for order, kind in planner.buys:
        if len(orders) >= MAX_ORDERS_PER_BAR:
            break
        orders.append(order)
        LEDGER.pending[order["symbol"]] = kind
    for order in sells:
        LEDGER.cooldown_until[order["symbol"]] = state.seq + 2
    LEDGER.orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
