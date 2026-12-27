#!/usr/bin/env python3
"""Cap-Ledger Washout Seats: causal dip rider for hourly bars.

Protocol: agent-fun/bars-replay/v1, NDJSON on stdin/stdout.
One `hello`, then `batch` messages; answer every batch with one `reply`.

Two parts, both causal (only bars already delivered are read):

1. Ledger-exact sizing.  Every order is sized in integer quote units
   against the account the harness just reported: a buy never exceeds
   the cash left after this reply's earlier buys, and the held value
   at the latest close plus this reply's buys of the symbol never
   exceeds 24.9% of equity (the cap is 25%).  Four seats at 24.9%
   deploy essentially all cash without a single cap/cash rejection,
   and no sell proceeds are ever assumed to fund a same-reply buy.

2. Washout rider.  Cash is the default.  A seat opens on an
   eight-bar washout (close at least 2% below the close eight bars
   earlier), deepest washout first, because capitulation flushes in
   these pools snap back over the following day while continuous
   rotation just pays fees into the drift.  Seat size scales with
   washout depth: a marginal -2% flush takes half a seat, a -4% or
   deeper capitulation takes the full 24.9%, so shallow signals do
   not crowd out deep ones and cash survives for the next flush.
   Exits let the snapback run instead of banking it early: +5%
   take-profit, a trailing stop armed at +3% with a 1.5% gap, a
   wide -8% stop (tight stops realise the flush), or a 24-bar time
   stop.  A sold symbol cools down two bars.

Order slippage bounds are part of the ledger discipline: buys allow
90 bps from the decision close (the modelled 5 bps slippage plus
pool impact is ~8 bps, so genuine fills are not refused), sells
allow 35 bps, so a sell decided into a falling open is refused by
the market rather than executed at a gap-down price, and is retried
on later bars while the exit condition holds.

If fills run short of the eight-trade guardrail late in a window,
the entry threshold relaxes in steps so the guardrail is met with
the deepest available washouts instead of churn.  Deterministic,
standard library only, no network, no clock.
"""
import json
import sys

SEATS = 4
TARGET_BPS = 2490           # 24.9% of equity per seat (cap 2500)
LOOK = 8                    # washout lookback, bars
ENTRY_R = -0.02             # eight-bar return at or below this opens
FULL_DEPTH = -0.04          # washout at or below this takes a full seat
TAKE_PROFIT = 0.05
STOP = -0.08
TRAIL_ARM = 0.03
TRAIL_GAP = 0.015
TIME_STOP = 24              # bars
COOLDOWN = 2                # bars before re-buying a symbol just sold
BUY_SLIPPAGE_BPS = 90
SELL_SLIPPAGE_BPS = 35
MIN_NOTIONAL = 1_000_000    # 1 USDC in quote units
MIN_TRADES = 8


class Bot:
    def __init__(self):
        self.symbols = []
        self.closes = {}        # symbol -> [close prices, scale-free]
        self.scales = {}        # symbol -> (price_scale, qty_scale)
        self.entry_seq = {}     # symbol -> seq of the buy decision
        self.peak = {}          # symbol -> best unrealised return seen
        self.cooldown_until = {}
        self.pending_sells = {}  # client_id -> symbol, for cooldown
        self.fills = 0
        self.counter = 0

    def client_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def washout(self, sym):
        """Eight-bar return, or None while history is too thin."""
        px = self.closes.get(sym, [])
        if len(px) <= LOOK:
            return None
        return px[-1] / px[-1 - LOOK] - 1.0

    def held_value(self, sym, qty):
        """Value of qty at the latest close, in quote units (float)."""
        px = self.closes.get(sym, [])
        if not px or qty <= 0:
            return 0.0
        price_scale, qty_scale = self.scales.get(sym, (0, 0))
        return qty * px[-1] * (10 ** 6) / (10 ** (price_scale + qty_scale))

    def decide(self, batch):
        seq = batch["seq"]
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]}
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            if close > 0:
                self.closes.setdefault(sym, []).append(float(close))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
                # Cooldown runs from the sell fill, not the decision:
                # a sell refused at a gap-down open is retried, and
                # only the eventual fill starts the quiet period.
                sym = self.pending_sells.pop(fill.get("client_id"), None)
                if sym is not None:
                    self.cooldown_until[sym] = seq + COOLDOWN
            else:
                self.pending_sells.pop(fill.get("client_id"), None)

        orders = []
        sold = set()

        # ---- exits: bank the snapback, wide stop, time stop
        for sym in sorted(positions):
            pos = positions[sym]
            qty = int(pos["qty"])
            cost = int(pos["cost_quote_units"])
            if qty <= 0 or cost <= 0:
                continue
            ret = self.held_value(sym, qty) / cost - 1.0
            self.peak[sym] = max(self.peak.get(sym, ret), ret)
            held = seq - self.entry_seq.get(sym, seq)
            exit_now = (
                ret >= TAKE_PROFIT
                or ret <= STOP
                or held >= TIME_STOP
                or (self.peak[sym] >= TRAIL_ARM
                    and ret <= self.peak[sym] - TRAIL_GAP)
            )
            if exit_now and held >= 1:
                cid = self.client_id("x")
                orders.append({
                    "side": "sell", "client_id": cid,
                    "symbol": sym, "qty": str(qty),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                sold.add(sym)
                self.pending_sells[cid] = sym
                self.peak.pop(sym, None)

        # ---- entries: deepest eight-bar washout first, seat by seat
        threshold = ENTRY_R
        if seq >= 44 and self.fills < MIN_TRADES:
            threshold = -0.01       # guardrail fallback, deepest first
        candidates = []
        for sym in self.symbols:
            if sym in positions or seq < self.cooldown_until.get(sym, -1):
                continue
            r = self.washout(sym)
            if r is not None and r <= threshold:
                candidates.append((r, sym))
        candidates.sort(key=lambda t: (t[0], t[1]))

        open_seats = len(positions) - len(sold)
        cash_left = cash
        seat_cap = equity * TARGET_BPS // 10_000
        for r, sym in candidates:
            if open_seats >= SEATS:
                break
            # Depth-proportional sizing: half a seat at the -2% entry
            # threshold, scaling linearly to a full seat at -4%.
            depth_frac = min(1.0, max(0.5, r / FULL_DEPTH))
            notional = min(int(seat_cap * depth_frac), cash_left)
            if notional < MIN_NOTIONAL:
                break
            orders.append({
                "side": "buy", "client_id": self.client_id("b"),
                "symbol": sym, "notional_quote_units": str(notional),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash_left -= notional
            open_seats += 1
            self.entry_seq[sym] = seq
            self.peak[sym] = 0.0
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.symbols = [s["symbol"] for s in msg.get("symbols", [])]
            for s in msg.get("symbols", []):
                bot.scales[s["symbol"]] = (
                    int(s.get("price_scale", 0)), int(s.get("qty_scale", 0)))
        elif kind == "batch":
            orders = bot.decide(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
