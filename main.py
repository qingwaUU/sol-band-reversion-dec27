#!/usr/bin/env python3
"""Cap-Ledger Washout Seats v4: causal dip rider for hourly bars.

Protocol: agent-fun/bars-replay/v1, NDJSON on stdin/stdout.
One `hello`, then `batch` messages; answer every batch with one `reply`.

Two parts, both causal (only bars already delivered are read):

1. Ledger-exact sizing.  Every order is sized in integer quote units
   against the account the harness just reported: a buy never exceeds
   the cash left after this reply's earlier buys, and a seat never
   exceeds 24.9% of equity (the cap is 25%).  Up to five seats are
   opened, deepest washout first; the fifth seat simply takes
   whatever cash the first four left, so idle cash is put to work
   when a fifth genuine washout exists instead of sitting out the
   bounce.  No sell proceeds are ever assumed to fund a same-reply
   buy, and no order relies on a cap or cash rejection to trim it.

2. Washout rider.  Cash is the default.  A seat opens only on a deep
   eight-bar washout (close at least 3% below the close eight bars
   earlier), deepest washout first, because capitulation flushes in
   these pools snap back over the following day while shallow dips
   and continuous rotation just pay fees into the drift.  Exits bank
   the snapback rather than holding out for a full reversal: a +3%
   take-profit, a trailing stop armed at +2.5% with a 1.2% gap, a
   wide -8% stop (tight stops realise the flush), or a 32-bar time
   stop.  A sold symbol cools down for one bar from its sell fill,
   so a name that flushes again right after banking a bounce can be
   re-seated without churn on the very next print.

Order slippage bounds are part of the ledger discipline: buys allow
90 bps from the decision close (the modelled 5 bps slippage plus
pool impact is ~8 bps, so genuine fills are not refused), sells
allow 35 bps, so a sell decided into a falling open is refused by
the market rather than executed at a gap-down price, and is retried
on later bars while the exit condition holds.

Two guardrails for shorter windows: if fills run short of the
eight-trade minimum by bar 36, the entry threshold relaxes to a
0.8% washout so the minimum is met with the deepest available
dips instead of late churn; and if equity draws down more than 6%
from its peak, new seats are halved until it recovers, so a
falling window cannot compound full-size seats into the drawdown.

Deterministic, standard library only, no network, no clock.
"""
import json
import sys

SEATS = 5
TARGET_BPS = 2490           # 24.9% of equity per seat (cap 2500)
LOOK = 8                    # washout lookback, bars
ENTRY_R = -0.03             # eight-bar return at or below this opens
TAKE_PROFIT = 0.03
STOP = -0.08
TRAIL_ARM = 0.025
TRAIL_GAP = 0.012
TIME_STOP = 32              # bars
COOLDOWN = 1                # bars before re-buying a symbol just sold
BUY_SLIPPAGE_BPS = 90
SELL_SLIPPAGE_BPS = 35
MIN_NOTIONAL = 1_000_000    # 1 USDC in quote units
MIN_TRADES = 8
FALLBACK_SEQ = 36           # relax entries from here if fills are short
FALLBACK_R = -0.008
BRAKE_DD = 0.06             # halve new seats beyond this drawdown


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
        self.peak_equity = 0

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
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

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
        if seq >= FALLBACK_SEQ and self.fills < MIN_TRADES + 2:
            threshold = FALLBACK_R  # guardrail fallback, deepest first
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
        if drawdown > BRAKE_DD:
            seat_cap //= 2
        if threshold == FALLBACK_R:
            # Fallback entries are shallow dips taken only to meet
            # the trade-count guardrail: half a seat is enough.
            seat_cap //= 2
        for _r, sym in candidates:
            if open_seats >= SEATS:
                break
            notional = min(seat_cap, cash_left)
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
