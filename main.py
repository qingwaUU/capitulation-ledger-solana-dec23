"""Breadth-Gated Dual-Sleeve Ledger — Hourly Solana (att4).

A deterministic, long-only trading bot for the make.fun bars-replay/v1
environment, built for a short scored window (72 hourly bars) that may
start cold, with no warm-up history.  Two sleeves share one book:

* Washout sleeve: buy capitulation.  Down 6%+ over 24 hours buys at
  the 25% per-symbol weight cap, down 3.5%+ buys half size; before a
  24-hour return exists, 6h/12h cold-start scales buy half size.
  Every washout entry requires the latest hour to have stopped
  falling, which keeps entries out of the steepest falling knife.
* Momentum sleeve: when market breadth is risk-on (median 12h return
  positive and at least five of seven names up over 12h), idle cash
  buys the strongest 12h names at cap weight instead of sitting out
  a trend.  A dip-only book forfeits a rising window and cannot beat
  buy-and-hold there; this sleeve exists for that regime.

Exits are sleeve-aware: washout positions rotate fast (+4.5%
take-profit, trailing give-back, 12-bar time stop) while momentum
positions ride (+8% take-profit, wider trail, 24-bar time stop, exit
when the 12h trend turns negative).  Both share a 5.5% stop.  A
trade-count guard keeps the >= 8 trades guardrail satisfied in a
quiet window.

Everything is decided from recorded bar history only: no clock, no
environment, no randomness, and symbols are always iterated in a
fixed sorted order, so replays are bit-for-bit reproducible.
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
MAX_POSITIONS = 5  # both sleeves can coexist
CAP_WEIGHT = 0.245  # full size, just under the 25% per-symbol cap
HALF_WEIGHT = 0.1225  # half size: shallow washouts, cold start
STAB_R1 = -0.005  # washout: latest hour may fall at most 0.5%

# Washout thresholds by lookback scale.
WASH_R24_DEEP = -0.06
WASH_R24 = -0.035
WASH_R12 = -0.03
WASH_R6 = -0.02

# Momentum sleeve: breadth gate and per-name qualification.
MOM_MEDIAN_R12 = 0.003  # median 12h return must exceed +0.3%
MOM_BREADTH = 5  # at least 5 of 7 names positive over 12h
MOM_MIN_R12 = 0.015  # the name itself up at least +1.5% over 12h
MOM_MAX_R1_DROP = -0.01  # and not falling more than 1% this hour

# Sleeve-aware exits.
EXIT_RULES = {
    "washout": {
        "take_profit": 0.045,
        "trail_arm": 0.03,
        "trail_giveback": 0.025,
        "time_stop": 12,
    },
    "momentum": {
        "take_profit": 0.08,
        "trail_arm": 0.05,
        "trail_giveback": 0.03,
        "time_stop": 24,
    },
}
STOP_LOSS = 0.055
STOP_MIN_HELD = 3
COOLDOWN_BARS = 1  # bars to wait before re-entering a sold symbol


class Ledger:
    """All mutable strategy state, updated once per bar."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}  # closes, oldest first
        self.meta = {}  # symbol -> {entry_seq, peak, entry_close, sleeve}
        self.pending_sleeve = {}  # symbol -> sleeve of the buy in flight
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
                "sleeve": LEDGER.pending_sleeve.pop(symbol, "washout"),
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

    def plan_buy(self, symbol, target_micro, sleeve):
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
        if symbol not in state.positions:
            LEDGER.pending_sleeve[symbol] = sleeve
        return True


def _exit_orders(state, feats):
    """Full-position sells under the sleeve-aware exit rules."""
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
                "sleeve": "washout",
            },
        )
        rules = EXIT_RULES[meta["sleeve"]]
        held = state.seq - meta["entry_seq"]
        pnl = _pnl(state, symbol)
        f = feats.get(symbol)
        trailing = (
            f is not None
            and meta["entry_close"] > 0
            and meta["peak"] / meta["entry_close"] - 1.0
            >= rules["trail_arm"]
            and f["close"] <= meta["peak"] * (1.0 - rules["trail_giveback"])
        )
        trend_dead = (
            meta["sleeve"] == "momentum"
            and held >= 4
            and f is not None
            and f["r12"] is not None
            and f["r12"] < 0.0
        )
        if (
            pnl >= rules["take_profit"]
            or (pnl <= -STOP_LOSS and held >= STOP_MIN_HELD)
            or held >= rules["time_stop"]
            or trailing
            or trend_dead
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


def _washout_signal(f):
    """Washout entry for one symbol: (qualifies, score, target weight).

    The lookback scale adapts to how much history exists, so the bot
    can trade a cold-start window from bar 6 instead of waiting for
    a 24-hour return.  Deep capitulation buys cap weight; a shallower
    washout buys half size and can be topped up if it deepens.
    """
    if f["r1"] < STAB_R1:
        return False, 0.0, 0.0
    if f["r24"] is not None:
        if f["r24"] <= WASH_R24_DEEP:
            return True, -(f["r24"] + f["dd24"]), CAP_WEIGHT
        return f["r24"] <= WASH_R24, -(f["r24"] + f["dd24"]), HALF_WEIGHT
    if f["r12"] is not None:
        return f["r12"] <= WASH_R12, -2.0 * f["r12"], HALF_WEIGHT
    return f["r6"] <= WASH_R6, -3.0 * f["r6"], HALF_WEIGHT


def _risk_on(feats):
    """Breadth gate: is the tape trending up broadly enough to ride?"""
    r12s = sorted(
        f["r12"] for f in feats.values() if f["r12"] is not None
    )
    if len(r12s) < 5:
        return False
    mid = len(r12s) // 2
    if len(r12s) % 2:
        median = r12s[mid]
    else:
        median = 0.5 * (r12s[mid - 1] + r12s[mid])
    breadth = sum(1 for r in r12s if r > 0.0)
    return median > MOM_MEDIAN_R12 and breadth >= MOM_BREADTH


def _entry_sleeves(state, feats, planner):
    """Washout buys first (deepest first), then momentum fills the book.

    A held washout name that still qualifies and sits below 23.5% of
    equity is topped back up toward its tier weight; that is how a
    half-size entry grows into a full position if the washout deepens
    or the 24-hour signal arrives.  Momentum names are only opened
    when the breadth gate is risk-on, ranked by volatility-adjusted
    12h strength, and never displace a washout buy.
    """
    washouts = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None:
            continue
        if state.seq < LEDGER.cooldown_until.get(symbol, -1):
            continue
        qualifies, score, weight = _washout_signal(f)
        if qualifies:
            washouts.append((symbol, score, weight))
    washouts.sort(key=lambda c: (-c[1], c[0]))

    for symbol, _score, weight in washouts:
        if symbol in state.positions:
            value = _position_value(state, symbol)
            target = weight * state.equity
            # Only top up on a real shortfall, never churn small
            # rebalances that just pay fees and slippage.
            if value < 0.85 * min(target, 0.235 * state.equity):
                planner.plan_buy(symbol, target - value, "washout")
        elif planner.held_count() < MAX_POSITIONS:
            planner.plan_buy(symbol, weight * state.equity, "washout")

    if not _risk_on(feats):
        return
    momentum = []
    for symbol in SYMBOLS:
        f = feats.get(symbol)
        if f is None or symbol in state.positions:
            continue
        if state.seq < LEDGER.cooldown_until.get(symbol, -1):
            continue
        if f["r12"] is None or f["r12"] < MOM_MIN_R12:
            continue
        if f["r1"] < MOM_MAX_R1_DROP:
            continue
        score = f["r12"] / (f["vol"] + 0.002)
        momentum.append((symbol, score))
    momentum.sort(key=lambda c: (-c[1], c[0]))

    for symbol, _score in momentum:
        if planner.held_count() >= MAX_POSITIONS:
            break
        planner.plan_buy(symbol, CAP_WEIGHT * state.equity, "momentum")


def _trade_count_guard(state, feats, planner):
    """Trade-count guard: stay above the >= 8 trades guardrail.

    From scored bar 36 on, if fewer than eight orders have been
    sent, buy the two strongest 6-hour movers in $900 probe size.
    Their exits create the remaining trades.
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
        if planner.plan_buy(symbol, 900 * MICRO, "washout"):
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
    _entry_sleeves(state, feats, planner)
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
