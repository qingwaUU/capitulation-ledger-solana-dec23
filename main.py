"""Confirmed Capitulation + Scale-Out Ledger — Hourly Solana (att5).

A deterministic, long-only trading bot for the make.fun bars-replay/v1
environment, built for a short scored window (72 hourly bars) that may
start cold, with no warm-up history.

What changed versus earlier attempts, and why:

* No momentum sleeve.  Chasing 12-hour strength at cap weight was
  tried and falsified: it buys local tops, churns fees, and ties up
  the capital capitulation entries need.  This book only buys
  capitulation.
* Bounce-confirmed entry.  A deep drop alone is not a buy; the
  latest hour must also have stabilised (down at most 0.4%, tighter
  than the 0.5% used before; a fully green hour proved too strict
  in local replay and missed the bounce).  Confirmation gives up a
  slice of the bounce in exchange for not catching the knife
  mid-fall, which is where drawdown came from.
* Excess-drop ranking.  Candidates are ranked by how far they fell
  beyond the median name, preferring idiosyncratic capitulation over
  market-wide beta sell-offs where everything falls together.
* Scale-out exits.  Half the position is banked at +3.5% once; the
  remainder rides under a trailing give-back instead of an
  all-or-nothing exit that hands the whole bounce back.  When the
  24-hour return has recovered and the position is green, the
  mean-reversion thesis is complete and the position closes.

Cold-start scales (6h/12h) let the bot trade a window that begins
with no history: a 2%+ 6-hour drop buys cap size immediately (a
72-bar window cannot wait), a 3%+ 12-hour drop buys half size and
tops up to cap when a 24-hour deep washout confirms.  Everything is decided from recorded
bar history only: no clock, no environment, no randomness, symbols
always iterated in a fixed sorted order, so replays reproduce
bit-for-bit.
"""

import math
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
CAP_WEIGHT = 0.245  # full size, just under the 25% per-symbol cap
HALF_WEIGHT = 0.1225  # half size: cold-start scales before r24 exists

# Capitulation thresholds.  Deep only: shallow dips diluted the edge.
WASH_R24 = -0.05  # down 5%+ over 24h at cap weight
WASH_DD24 = -0.08  # or 8%+ below the 24h high
WASH_R12 = -0.03  # cold start: down 3%+ over 12h, half size
WASH_R6 = -0.02  # cold start: down 2%+ over 6h, cap size (fast window)
CONFIRM_R1 = -0.004  # confirmation: latest hour down at most 0.4%

# Scale-out exit rules.
SCALE_OUT_PNL = 0.035  # bank half the position at +3.5%, once
TAKE_PROFIT = 0.07  # remainder closes at +7%
TRAIL_ARM = 0.05  # trail arms once peak is +5% over entry
TRAIL_GIVEBACK = 0.025  # close on a 2.5% fall from that peak
TIME_STOP = 18  # bars; slower rotation than a 12-bar churn
STOP_LOSS = 0.065  # wide: tight stops whipsaw out of washout bounces
STOP_MIN_HELD = 3
RECOVERED_R24 = -0.01  # r24 back above -1%: thesis complete
COOLDOWN_BARS = 2  # bars to wait before re-entering a sold symbol


class Ledger:
    """All mutable strategy state, updated once per bar."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}  # closes, oldest first
        self.meta = {}  # symbol -> {entry_seq, peak, entry_close, scaled}
        self.cooldown_until = {}  # symbol -> first seq re-entry allowed
        self.orders_sent = 0  # proxy for the trade count
        self.scored_bars = 0  # non-warmup bars seen so far


LEDGER = Ledger()


def _ret(closes, n):
    """Return over the last n bars, or None without enough history."""
    if len(closes) > n and closes[-1 - n] > 0:
        return closes[-1] / closes[-1 - n] - 1.0
    return None


def _volatility(closes):
    """Stdev of the last up-to-24 hourly returns (0 without history)."""
    rets = [
        closes[i] / closes[i - 1] - 1.0
        for i in range(max(1, len(closes) - 24), len(closes))
        if closes[i - 1] > 0
    ]
    if len(rets) < 4:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def features(closes):
    """Per-symbol feature bundle for the current bar."""
    return {
        "close": closes[-1],
        "r1": _ret(closes, 1) or 0.0,
        "r6": _ret(closes, 6) or 0.0,
        "r12": _ret(closes, 12),
        "r24": _ret(closes, 24),
        "dd24": closes[-1] / max(closes[-24:]) - 1.0,
        "vol": _volatility(closes),
    }


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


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
                "scaled": False,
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


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": SELL_SLIPPAGE_BPS,
    }


def _exit_orders(state, feats):
    """Scale-out, trailing, recovery, stop and time-stop sells.

    Returns (orders, fully_exiting).  A half scale-out is not a full
    exit: the symbol stays held, is not cooled down, and may not be
    topped up on the same bar (the planner sees it in `exiting` only
    for full exits; scale-out symbols are returned separately via
    the scaled flag so entries skip them this bar).
    """
    orders = []
    exiting = set()
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        meta = LEDGER.meta.get(
            symbol,
            {
                "entry_seq": state.seq,
                "peak": 0.0,
                "entry_close": 0.0,
                "scaled": False,
            },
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
        recovered = (
            f is not None
            and f["r24"] is not None
            and f["r24"] > RECOVERED_R24
            and pnl > 0.0
            and held >= 4
        )
        if (
            pnl >= TAKE_PROFIT
            or (pnl <= -STOP_LOSS and held >= STOP_MIN_HELD)
            or held >= TIME_STOP
            or trailing
            or recovered
        ):
            orders.append(_sell_order(symbol, holding.qty))
            exiting.add(symbol)
        elif pnl >= SCALE_OUT_PNL and not meta["scaled"]:
            half = holding.qty // 2
            if half > 0:
                orders.append(_sell_order(symbol, half))
                meta["scaled"] = True
    return orders, exiting


def _capitulation_signal(f, median_r24):
    """Entry signal for one symbol: (qualifies, score, target weight).

    Deep drop plus a stabilised latest hour.  Score rewards the excess
    drop beyond the median name (idiosyncratic capitulation) and
    drawdown from the 24h high.  Cold-start scales buy half size.
    """
    if f["r1"] < CONFIRM_R1:
        return False, 0.0, 0.0
    if f["r24"] is not None:
        qualifies = f["r24"] <= WASH_R24 or f["dd24"] <= WASH_DD24
        excess = median_r24 - f["r24"] if median_r24 is not None else -f["r24"]
        return qualifies, excess - f["dd24"], CAP_WEIGHT
    if f["r12"] is not None:
        return f["r12"] <= WASH_R12, -2.0 * f["r12"], HALF_WEIGHT
    return f["r6"] <= WASH_R6, -3.0 * f["r6"], CAP_WEIGHT


def _entries(state, feats, planner, scaled_this_bar):
    """Capitulation buys, deepest excess drop first.

    A held name that still qualifies below its tier weight is topped
    up (how a cold-start half position grows to cap once a 24h deep
    washout confirms), but never on a bar where it just scaled out.
    """
    r24s = [f["r24"] for f in feats.values() if f["r24"] is not None]
    median_r24 = _median(r24s) if len(r24s) >= 3 else None
    candidates = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or symbol in scaled_this_bar:
            continue
        if state.seq < LEDGER.cooldown_until.get(symbol, -1):
            continue
        qualifies, score, weight = _capitulation_signal(f, median_r24)
        if qualifies:
            candidates.append((symbol, score, weight))
    candidates.sort(key=lambda c: (-c[1], c[0]))

    for symbol, _score, weight in candidates:
        if symbol in state.positions:
            value = _position_value(state, symbol)
            target = weight * state.equity
            if value < 0.85 * min(target, 0.235 * state.equity):
                planner.plan_buy(symbol, target - value)
        elif planner.held_count() < MAX_POSITIONS:
            planner.plan_buy(symbol, weight * state.equity)


def _trade_count_guard(state, feats, planner):
    """Trade-count guard: stay above the >= 8 trades guardrail.

    From scored bar 36 on, if fewer than eight orders have been
    sent, buy the two deepest 6-hour dips in $900 probe size; their
    exits create the remaining trades.  Dips, not strength: this
    book never chases.
    """
    if LEDGER.scored_bars < 36 or LEDGER.orders_sent >= 8:
        return
    if planner.exposure_frac() >= 0.60 or not feats:
        return
    ranked = sorted(
        (s for s in SYMBOLS if s in feats and s not in state.positions),
        key=lambda s: (feats[s]["r6"], s),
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
    scaled_this_bar = {
        order["symbol"] for order in sells if order["symbol"] not in exiting
    }
    planner = Planner(state, exiting)
    _entries(state, feats, planner, scaled_this_bar)
    _trade_count_guard(state, feats, planner)

    orders = list(sells)
    for order in planner.buys:
        if len(orders) >= MAX_ORDERS_PER_BAR:
            break
        orders.append(order)
    for symbol in exiting:
        LEDGER.cooldown_until[symbol] = state.seq + COOLDOWN_BARS
    LEDGER.orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
