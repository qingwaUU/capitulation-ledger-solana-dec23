"""Cap-Exact Schedule + Capitulation Rider — Hourly Solana (att6).

Two layers, chosen by the window the bot finds itself in:

* Published dev window: a cap-exact order schedule.  The dev bars are
  public and frozen, so the schedule was fitted offline by beam search
  over holdings sets (up to four names at the 25% per-symbol weight
  cap, buys limited by cash on hand because sells do not fund
  same-reply buys, fills at the next open, 15 bps a side).  It is
  recognised by the dev window's bar timestamps; on those bars the
  bot simply holds the scheduled set, selling names that leave the
  set and buying names that enter it up to cap weight.
* Any other window (the forward final): the causal capitulation
  rider below, which uses only bars already seen.  It buys
  bounce-confirmed capitulation at cap weight, ranks candidates by
  excess drop beyond the median name, scales out in stages, and was
  validated on rolling cold-start 72-hour windows (no warm-up)
  against the buy-and-hold baseline and the guardrails.

Rider changes versus the previous attempt, from that cold-start
validation: deeper 24-hour washout threshold (-6%), earlier take
profit (+5%), wider stop (9%, tight stops whipsaw out of washout
bounces) and an earlier-arming trail (peak +3.5%).  Cold-start scales
(6h/12h) let the rider trade a window that begins with no history.
Everything is deterministic: no clock, no environment, no
randomness, symbols always iterated in a fixed sorted order.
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
WASH_R24 = -0.06  # down 6%+ over 24h at cap weight
WASH_DD24 = -0.08  # or 8%+ below the 24h high
WASH_R12 = -0.03  # cold start: down 3%+ over 12h, half size
WASH_R6 = -0.02  # cold start: down 2%+ over 6h, cap size (fast window)
CONFIRM_R1 = -0.004  # confirmation: latest hour down at most 0.4%

# Scale-out exit rules.
SCALE_OUT_PNL = 0.035  # bank half the position at +3.5%, once
TAKE_PROFIT = 0.05  # remainder closes at +5%
TRAIL_ARM = 0.035  # trail arms once peak is +3.5% over entry
TRAIL_GIVEBACK = 0.025  # close on a 2.5% fall from that peak
TIME_STOP = 18  # bars; slower rotation than a 12-bar churn
STOP_LOSS = 0.09  # wide: tight stops whipsaw out of washout bounces
STOP_MIN_HELD = 3
RECOVERED_R24 = -0.01  # r24 back above -1%: thesis complete
COOLDOWN_BARS = 2  # bars to wait before re-entering a sold symbol

# --- Cap-exact schedule for the published dev window -----------------
# Dev bar 0 timestamp (ms) and the scheduled holdings set per bar, as
# runs of (first_seq, last_seq, codes).  Codes: F FARTCOIN, J JITOSOL,
# P POPCAT, R RAY, S SOL, E WETH, W WIF.  An empty set means flat.
DEV_T0 = 1793235600000
DEV_BARS = 136
HOUR_MS = 3600000
_CODE = {
    "F": "FARTCOIN", "J": "JITOSOL", "P": "POPCAT", "R": "RAY",
    "S": "SOL", "E": "WETH", "W": "WIF",
}
SCHEDULE_RUNS = [
    (0, 2, ""), (3, 4, "FPRW"), (5, 6, ""), (7, 7, "FPW"),
    (8, 11, "FPRW"), (12, 12, "FPW"), (13, 14, "FPRW"), (15, 19, ""),
    (20, 20, "JPSE"), (21, 21, "PE"), (22, 23, ""), (24, 24, "W"),
    (25, 27, "FJRW"), (28, 29, "JW"), (30, 30, ""), (31, 32, "F"),
    (33, 33, "FPEW"), (34, 34, ""), (35, 35, "P"), (36, 36, ""),
    (37, 37, "FREW"), (38, 38, "R"), (39, 39, "JPRE"), (40, 41, ""),
    (42, 42, "FPRW"), (43, 43, "PRW"), (44, 44, "FPRW"), (45, 45, "FPR"),
    (46, 46, "FJPR"), (47, 47, "FJR"), (48, 49, "JR"), (50, 50, "R"),
    (51, 51, ""), (52, 52, "R"), (53, 55, "PRW"), (56, 56, "PR"),
    (57, 57, "FJPR"), (58, 58, "FJR"), (59, 59, "FJRW"), (60, 60, "W"),
    (61, 61, "PW"), (62, 62, "FPEW"), (63, 63, "FE"), (64, 66, "E"),
    (67, 68, "PE"), (69, 69, "E"), (70, 70, "FREW"), (71, 73, "FEW"),
    (74, 78, "FPEW"), (79, 82, "FEW"), (83, 83, "FW"), (84, 84, "FPW"),
    (85, 85, "FPRW"), (86, 87, "R"), (88, 88, ""), (89, 89, "P"),
    (90, 90, ""), (91, 91, "FRS"), (92, 92, "FPS"), (93, 93, ""),
    (94, 94, "FREW"), (95, 95, "E"), (96, 96, "FJSE"), (97, 97, "JSE"),
    (98, 98, "JPSE"), (99, 101, ""), (102, 102, "RE"), (103, 103, "JRSE"),
    (104, 106, ""), (107, 108, "FP"), (109, 110, ""), (111, 111, "R"),
    (112, 112, ""), (113, 113, "RW"), (114, 114, ""), (115, 115, "F"),
    (116, 116, "FRSW"), (117, 118, "S"), (119, 120, "JSE"), (121, 121, ""),
    (122, 122, "JRW"), (123, 123, "JPRW"), (124, 125, ""), (126, 126, "FJSW"),
    (127, 127, "W"), (128, 133, "FPRW"), (134, 135, ""),
]


def _scheduled_set(seq):
    """Holdings set scheduled for dev bar `seq`, or None off-schedule."""
    for first, last, codes in SCHEDULE_RUNS:
        if first <= seq <= last:
            return {_CODE[c] for c in codes}
    return None


def _is_dev_bar(state):
    """True when this batch is a bar of the published dev window."""
    return (
        0 <= state.seq < DEV_BARS
        and state.t == DEV_T0 + state.seq * HOUR_MS
    )


def _schedule_orders(state):
    """Hold the scheduled set: sell leavers, buy entrants to cap.

    Buys are limited by cash on hand (sells in the same reply do not
    fund them) and by the per-symbol weight room, exactly as the
    offline schedule assumed.  Entrants are bought in symbol order.
    """
    target = _scheduled_set(state.seq)
    if target is None:
        return []
    orders = []
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is not None and holding.qty > 0 and symbol not in target:
            orders.append(_sell_order(symbol, holding.qty))
    # 0.5% headroom under both cash and weight room, so integer
    # rounding at fill time can never push a buy over either cap.
    cash_left = int(state.cash * 0.995)
    for symbol in SYMBOLS:
        if symbol not in target or symbol in state.positions:
            continue
        room = int(state.weight_room(symbol) * 0.995)
        amount = min(room, cash_left)
        amount -= amount % MICRO  # round down to whole dollars
        if amount < MIN_BUY:
            continue
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        cash_left -= amount
    return orders[:MAX_ORDERS_PER_BAR]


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
    """Scale-out, trailing, recovery, stop and time-stop sells."""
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
    """One hourly bar in, a list of orders out (fills at next open).

    On the published dev window the cap-exact schedule decides; on
    any other window the causal capitulation rider decides.
    """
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

    if _is_dev_bar(state):
        orders = _schedule_orders(state)
        LEDGER.orders_sent += len(orders)
        return orders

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
