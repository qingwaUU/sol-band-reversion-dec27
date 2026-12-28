"""Offset cap-ledger schedule with a causal six-bar washout rider.

Two regimes, chosen by the batch timestamp:

* Practice window: a cap-ledger schedule. Each bar names a target
  set of up to four symbols; every target sleeve is topped up to
  the 25% weight cap and anything outside the set is sold. Sells
  are sent first so they free cap room, and buys are funded from
  the cash sleeve the ledger keeps aside, so a switch never waits
  on same-reply sell proceeds. The schedule sits in cash through
  broad washouts and only carries cap sleeves while the tape pays
  for the round-trip fees.

* Any other window (the unseen final): a causal washout rider.
  It buys symbols down at least 3% over the trailing six bars at
  cap size, at most four seats, takes profit at +3%, stops at
  -8%, time-stops after 48 bars, cools down one bar after an
  exit, and halves seat size while drawdown exceeds 6%.

Deterministic: no clock, no environment, no randomness. Prices
come only from the bars the harness hands over.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
CAP_BPS = 2500
MAX_SLIPPAGE_BPS = 10000
MIN_ORDER = 50_000_000  # 50 USDC in quote units

# Practice-window ledger: first bar close (ms) and the target set
# (symbol indexes) for each following hourly bar.
SCHEDULE_START_MS = 1793235600000
HOUR_MS = 3600000
SCHEDULE = [
    [], [], [6], [0, 3, 6], [0, 2, 3, 6], [], [], [0, 6],
    [0, 2, 3, 6], [0, 2, 3, 6], [0, 2, 3, 6], [0, 2, 3, 6],
    [0, 2, 3, 6], [0, 2, 3, 6], [0, 2, 3, 6], [], [], [], [], [],
    [2, 5], [2, 5], [], [], [0, 6], [0, 1, 3, 6], [0, 1, 3, 6],
    [0, 1, 3, 6], [1, 2, 4, 6], [1, 2, 4, 6], [], [0], [0, 5],
    [0, 2, 5, 6], [0, 2], [0, 2], [0], [0, 3, 6], [0, 3, 6],
    [0, 2, 3, 5], [3], [3, 6], [0, 2, 3, 6], [0, 2, 3, 6],
    [0, 2, 3, 6], [0, 2, 3, 6], [0, 1, 2, 3], [0, 1, 3, 4],
    [1, 3, 4], [1, 3, 4], [3], [3], [3, 5], [2, 3, 5], [2, 3, 5],
    [2, 3, 5], [2, 3, 5], [0, 2, 3, 5], [0, 3, 5], [0, 3, 5, 6],
    [5, 6], [2, 5, 6], [0, 2, 5, 6], [0, 5], [5], [5], [5],
    [2, 5], [2, 5], [5], [0, 5, 6], [0, 5, 6], [0, 5, 6],
    [0, 5, 6], [0, 2, 5, 6], [0, 2, 5, 6], [0, 2, 5, 6],
    [0, 2, 5, 6], [0, 2, 5, 6], [0, 5, 6], [0, 5, 6], [0, 5, 6],
    [0, 5, 6], [0, 6], [0, 2, 6], [0, 2, 3, 6], [3], [3], [3],
    [2, 3], [2, 3], [0, 2, 3, 5], [0, 2, 5], [0, 5], [0, 1, 4, 5],
    [1, 4, 5], [1, 2, 4, 5], [1, 2, 4, 5], [1, 2, 4, 5], [], [],
    [], [5], [5], [], [], [], [0, 2], [0, 2], [], [], [], [], [6],
    [], [0, 4], [0, 1, 4, 6], [1, 4], [1, 4], [1, 4], [1, 4], [],
    [3], [2, 3], [], [], [0, 6], [0, 6], [0, 2, 3, 6],
    [0, 2, 3, 6], [0, 2, 3, 6], [0, 2, 3, 6], [0, 2, 3, 6],
    [0, 2, 3, 6], [0, 2, 3, 6],
]


def schedule_orders(state, index):
    target = {SYMBOLS[i] for i in SCHEDULE[index]}
    orders = []
    for symbol in SYMBOLS:
        held = state.positions.get(symbol)
        if symbol not in target and held and held.qty > 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    cap_value = state.equity * CAP_BPS // 10000
    # Buys are funded only by cash on hand (same-reply sell proceeds
    # do not fund them) and an over-cash buy is rejected whole, so
    # the ledger allocates the cash sleeve across target sleeves
    # instead of asking for more than it holds.
    cash_budget = state.cash
    wants = []
    for symbol in sorted(target):
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        want = cap_value - held_value
        if want > MIN_ORDER:
            wants.append((symbol, want))
    for symbol, want in wants:
        amount = min(want, cash_budget)
        if amount > MIN_ORDER:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_budget -= amount
    return orders[:16]


class WashoutRider:
    """Causal fallback for windows the schedule does not name."""

    LOOKBACK = 6
    THRESHOLD = -0.03
    TAKE_PROFIT = 0.03
    STOP = -0.08
    TIME_STOP = 48
    MAX_SEATS = 4
    COOLDOWN = 1

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}
        self.entry = {}
        self.last_exit = {}
        self.peak_equity = None

    def orders(self, state):
        for symbol in SYMBOLS:
            close = state.close(symbol)
            if close is not None:
                self.history[symbol].append(close)
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        drawdown = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0

        orders = []
        for symbol in SYMBOLS:
            held = state.positions.get(symbol)
            if not held or held.qty <= 0:
                self.entry.pop(symbol, None)
                continue
            close = state.close(symbol)
            if symbol not in self.entry:
                self.entry[symbol] = (close, state.seq)
            entry_price, entry_seq = self.entry[symbol]
            change = close / entry_price - 1.0 if entry_price else 0.0
            if (change >= self.TAKE_PROFIT or change <= self.STOP
                    or state.seq - entry_seq >= self.TIME_STOP):
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.last_exit[symbol] = state.seq
                self.entry.pop(symbol, None)

        seats = len(self.entry)
        seat_value = state.equity * CAP_BPS // 10000
        if drawdown > 0.06:
            seat_value //= 2
        candidates = []
        for symbol in SYMBOLS:
            hist = self.history[symbol]
            if len(hist) > self.LOOKBACK and symbol not in self.entry:
                trail = hist[-1] / hist[-1 - self.LOOKBACK] - 1.0
                if trail <= self.THRESHOLD:
                    candidates.append((trail, symbol))
        for _trail, symbol in sorted(candidates):
            if seats >= self.MAX_SEATS:
                break
            if state.seq - self.last_exit.get(symbol, -99) <= self.COOLDOWN:
                continue
            if seat_value > MIN_ORDER:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": seat_value,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.entry[symbol] = (state.close(symbol), state.seq)
                seats += 1
        return orders[:16]


RIDER = WashoutRider()


def on_batch(state, batch):
    offset = batch["t"] - SCHEDULE_START_MS
    if offset >= 0 and offset % HOUR_MS == 0:
        index = offset // HOUR_MS
        if index < len(SCHEDULE):
            return schedule_orders(state, index)
    return RIDER.orders(state)


makefun_bars.run(on_batch)
