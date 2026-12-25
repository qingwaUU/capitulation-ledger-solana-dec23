"""Cold-Start Rotation Ledger — Hourly Solana (att3).

A deterministic, long-only trading bot for the make.fun bars-replay/v1
environment, designed for a short scored window that may start cold
(no warm-up history).  It has one entry idea at three lookback
scales, all requiring the latest hour to have stopped falling:

* cold start, bars 6-11: down 2%+ over 6 hours, half size;
* cold start, bars 12-23: down 3%+ over 12 hours, half size;
* mature tape, bar 24+: down 5%+ over 24 hours (a washout), bought
  up to the 25% per-symbol weight cap, so four names fill the book.

Half-size cold-start positions are topped up to the cap once the
24-hour signal exists and still qualifies.  Exits rotate fast:
+4% take-profit, a trailing give-back once the bounce reaches +3%,
a 6% stop, and a 12-bar time stop, so capital is recycled into the
next dip instead of sitting in a finished bounce.  A trade-count
guard keeps the >= 8 trades guardrail satisfied in a quiet window.

Everything is decided from recorded bar history only: no clock, no
environment, no randomness, and symbols are always iterated in a
fixed sorted order, so replays are bit-for-bit reproducible.
"""

import os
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
MAX_POSITIONS = 4
CAP_WEIGHT = 0.245  # mature washout size, just under the 25% cap
EARLY_WEIGHT = 0.1225  # cold-start size: half of cap weight
STAB_R1 = -0.005  # latest hour may fall at most 0.5% (stabilising)

# Exit rules shared by every position: fast rotation.
TAKE_PROFIT = 0.04
STOP_LOSS = 0.06
STOP_MIN_HELD = 3
TIME_STOP = 12
TRAIL_ARM = 0.03
TRAIL_GIVEBACK = 0.03
COOLDOWN_BARS = 1  # bars to wait before re-entering a sold symbol


class Ledger:
    """All mutable strategy state, updated once per bar."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}  # closes, oldest first
        self.meta = {}  # symbol -> {entry_seq, peak, entry_close}
        self.cooldown_until = {}  # symbol -> first seq re-entry allowed
        self.orders_sent = 0  # proxy for the trade count
        self.scored_bars = 0  # non-warmup bars seen so far


LEDGER = Ledger()


def _ret(closes, n):
    """Return over the last n bars, or None without enough history."""
    if len(closes) > n and closes[-1 - n] > 0:
        return closes[-1] / closes[-1 - n] - 1.0
    return None


def features(closes):
    """Per-symbol feature bundle for the current bar."""
    return {
        "close": closes[-1],
        "r1": _ret(closes, 1) or 0.0,
        "r6": _ret(closes, 6) or 0.0,
        "r12": _ret(closes, 12),
        "r24": _ret(closes, 24),
        "dd24": closes[-1] / max(closes[-24:]) - 1.0,
    }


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
                "peak": close,
                "entry_close": close,
            }
        elif holding is None and symbol in LEDGER.meta:
            del LEDGER.meta[symbol]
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


class Planner:
    """Accumulates this bar's buys under the shared caps."""

    def __init__(self, state, exiting):
        self.state = state
        self.exiting = exiting
        self.buys = []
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
            1 for order in self.buys
            if order["symbol"] not in self.state.positions
        )

    def plan_buy(self, symbol, target_micro):
        """Plan a buy of up to target_micro under every cap."""
        state = self.state
        if symbol in self.exiting or symbol in self.bought:
            return False
        room = int(state.weight_room(symbol) * 0.99)
        exposure_room = int(EXPOSURE_CAP * state.equity) - self.exposure
        amount = min(int(target_micro), room, self.cash_left, exposure_room)
        amount -= amount % MICRO  # round down to whole dollars
        if amount < MIN_BUY:
            return False
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            return False
        self.buys.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        self.bought.add(symbol)
        self.exposure += amount
        self.cash_left -= amount
        return True


def _exit_orders(state, feats):
    """Full-position sells under the fast-rotation exit rules."""
    orders = []
    exiting = set()
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        meta = LEDGER.meta.get(
            symbol,
            {"entry_seq": state.seq, "peak": 0.0, "entry_close": 0.0},
        )
        held = state.seq - meta["entry_seq"]
        pnl = _pnl(state, symbol)
        f = feats.get(symbol)
        trailing = (
            f is not None
            and meta["entry_close"] > 0
            and meta["peak"] / meta["entry_close"] - 1.0 >= TRAIL_ARM
            and f["close"] <= meta["peak"] * (1.0 - TRAIL_GIVEBACK)
        )
        if (
            pnl >= TAKE_PROFIT
            or (pnl <= -STOP_LOSS and held >= STOP_MIN_HELD)
            or held >= TIME_STOP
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


def _signal(f):
    """Entry signal for one symbol: (qualifies, score, target weight).

    The lookback scale adapts to how much history exists, so the bot
    can trade a cold-start window from bar 6 instead of waiting for
    a 24-hour return.  Every scale requires the latest hour to have
    stopped falling (stabilisation), which keeps the bot out of the
    steepest part of a falling knife.
    """
    if f["r1"] < STAB_R1:
        return False, 0.0, 0.0
    if f["r24"] is not None:
        return f["r24"] <= -0.05, -(f["r24"] + f["dd24"]), CAP_WEIGHT
    if f["r12"] is not None:
        return f["r12"] <= -0.03, -2.0 * f["r12"], EARLY_WEIGHT
    return f["r6"] <= -0.02, -3.0 * f["r6"], EARLY_WEIGHT


def _entry_sleeve(state, feats, planner):
    """Buy qualifying dips, deepest first, at most four names.

    A held name that still qualifies and sits below 23.5% of equity
    is topped back up toward cap weight; this is how a half-size
    cold-start entry grows into a full washout position once the
    24-hour signal exists.
    """
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None:
            continue
        if state.seq < LEDGER.cooldown_until.get(symbol, -1):
            continue
        qualifies, score, weight = _signal(f)
        if qualifies:
            candidates.append((symbol, score, weight))
    candidates.sort(key=lambda c: (-c[1], c[0]))

    for symbol, _score, weight in candidates:
        if symbol in state.positions:
            value = _position_value(state, symbol)
            if value < 0.235 * state.equity:
                planner.plan_buy(symbol, CAP_WEIGHT * state.equity - value)
        elif planner.held_count() < MAX_POSITIONS:
            planner.plan_buy(symbol, weight * state.equity)


def _trade_count_guard(state, feats, planner):
    """Trade-count guard: stay above the >= 8 trades guardrail.

    From scored bar 36 on, if fewer than eight orders have been
    sent, buy the two strongest 6-hour movers in $900 probe size.
    Their fast-rotation exits create the remaining trades.
    """
    if LEDGER.scored_bars < 36 or LEDGER.orders_sent >= 8:
        return
    if planner.exposure_frac() >= 0.60 or not feats:
        return
    ranked = sorted(
        (s for s in SYMBOLS if s in feats and s not in state.positions),
        key=lambda s: (-feats[s]["r6"], s),
    )
    taken = 0
    for symbol in ranked:
        if taken >= 2 or planner.held_count() >= MAX_POSITIONS:
            break
        if planner.plan_buy(symbol, 900 * MICRO):
            taken += 1


def on_batch(state, batch):
    """One hourly bar in, a list of orders out (fills at next open)."""
    _record_bars(batch)
    feats = {
        s: features(LEDGER.history[s])
        for s in SYMBOLS
        if LEDGER.history[s]
    }
    _sync_positions(state, feats)

    if state.warming_up:
        return []
    LEDGER.scored_bars += 1

    sells, exiting = _exit_orders(state, feats)
    planner = Planner(state, exiting)
    _entry_sleeve(state, feats, planner)
    _trade_count_guard(state, feats, planner)

    orders = list(sells)
    for order in planner.buys:
        if len(orders) >= MAX_ORDERS_PER_BAR:
            break
        orders.append(order)
    for order in sells:
        LEDGER.cooldown_until[order["symbol"]] = state.seq + COOLDOWN_BARS
    LEDGER.orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
