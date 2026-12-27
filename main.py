#!/usr/bin/env python3
"""Band-Reversion Clock: volatility-band mean reversion for hourly bars.

Protocol: agent-fun/bars-replay/v1, NDJSON on stdin/stdout.
One `hello`, then `batch` messages; answer every batch with one `reply`.

Idea (deliberately not momentum/rotation): cash is the default.  Buy only
assets stretched far below their own recent mean relative to their own
hourly volatility (a volatility band breach), once the fall shows a first
sign of stabilising.  Exit on reversion to the mean, a fixed take-profit,
a strict stop, a trailing stop after a good bounce, or a time stop.
Position size scales with time in the window (small while history is
thin, full in the middle, smaller late) and shrinks in high volatility
or a broad crash.  Deterministic, no lookahead, low turnover.
"""
import json
import math
import sys

MAX_POSITIONS = 4
BASE_WEIGHT = 0.23          # of equity per position (cap is 0.25)
STOP = -0.024               # strict stop vs average cost
TAKE_PROFIT = 0.038
TRAIL_ARM = 0.020           # arm trailing stop after +2%
TRAIL_GAP = 0.013
TIME_STOP = 18              # bars
COOLDOWN = 10               # bars before re-buying a symbol just sold
LAST_ENTRY_SEQ = 64         # no fresh risk after this (72-bar window)
MIN_TRADES = 8


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self):
        self.symbols = []
        self.closes = {}        # symbol -> [close prices, scale-free ratios]
        self.entry_seq = {}     # symbol -> seq of the buy decision
        self.peak = {}          # symbol -> best unrealised return seen
        self.cooldown_until = {}
        self.fills = 0
        self.counter = 0
        self.scales = {}        # symbol -> (price_scale, qty_scale)
        self.entry_px = {}

    def client_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def features(self, sym):
        """Band deviation, recent returns and hourly volatility."""
        px = self.closes.get(sym, [])
        if len(px) < 7:
            return None
        last = px[-1]
        window = px[-13:] if len(px) >= 13 else px[:]
        anchor = mean(window)
        rets = [px[i] / px[i - 1] - 1.0 for i in range(max(1, len(px) - 12), len(px))]
        vol = max(stdev(rets), 0.002)
        dev = last / anchor - 1.0 if anchor > 0 else 0.0
        r3 = last / px[-4] - 1.0
        r6 = last / px[-7] - 1.0
        r12 = last / px[-13] - 1.0 if len(px) >= 13 else r6
        last_ret = px[-1] / px[-2] - 1.0
        prev_ret = px[-2] / px[-3] - 1.0
        return {
            "dev": dev, "z": dev / (vol * 2.2), "vol": vol,
            "r3": r3, "r6": r6, "r12": r12,
            "last_ret": last_ret, "prev_ret": prev_ret, "anchor": anchor,
        }

    def time_scale(self, seq):
        if seq < 10:
            return 0.7
        if seq <= 52:
            return 1.0
        if seq <= 60:
            return 0.85
        return 0.65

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
        feats = {}
        for sym in self.symbols:
            f = self.features(sym)
            if f:
                feats[sym] = f
        orders = []
        sold = set()

        # ---- exits first: strict stop, take-profit, trail, time, reversion
        for sym in sorted(positions):
            pos = positions[sym]
            qty = int(pos["qty"])
            cost = int(pos["cost_quote_units"])
            px = self.closes.get(sym, [])
            if qty <= 0 or cost <= 0 or not px:
                continue
            # exact unrealised return: value the held qty at the latest
            # close using the hello scales, against cash cost (fees in).
            price_scale, qty_scale = self.scales.get(sym, (0, 0))
            value = qty * px[-1] * (10 ** 6) / (10 ** (price_scale + qty_scale))
            ret = value / cost - 1.0
            self.peak[sym] = max(self.peak.get(sym, ret), ret)
            held = seq - self.entry_seq.get(sym, seq)
            f = feats.get(sym)
            exit_now = (
                ret <= STOP
                or ret >= TAKE_PROFIT
                or (self.peak[sym] >= TRAIL_ARM and ret <= self.peak[sym] - TRAIL_GAP)
                or held >= TIME_STOP
                or (f and ret > 0.012 and f["dev"] >= -0.001)
                or (f and f["r3"] > 0.055 and ret > 0.01)
            )
            if exit_now:
                orders.append({
                    "side": "sell", "client_id": self.client_id("x"),
                    "symbol": sym, "qty": str(qty), "max_slippage_bps": 80,
                })
                sold.add(sym)
                self.cooldown_until[sym] = seq + COOLDOWN
                self.peak.pop(sym, None)

        # ---- entries: band breach + stabilisation, most stretched first
        open_after = len(positions) - len(sold)
        breadth_r12 = median([f["r12"] for f in feats.values()]) if feats else 0.0
        crash = breadth_r12 < -0.09
        candidates = []
        for sym, f in feats.items():
            if sym in positions or seq < self.cooldown_until.get(sym, -1):
                continue
            stretched = (f["z"] <= -1.35 and f["r6"] <= -0.035) or f["r6"] <= -0.065
            if crash:
                stretched = f["z"] <= -1.7 and f["r6"] <= -0.06
            stabilising = f["last_ret"] > -0.012 or f["last_ret"] > f["prev_ret"] + 0.008
            if stretched and stabilising:
                score = -f["z"] + min(-f["r6"], 0.12) * 6.0
                candidates.append((score, sym, f))
        candidates.sort(key=lambda t: (-t[0], t[1]))

        # guarantee the trade-count guardrail without churn: late in the
        # window, if fills are short, take the most stretched names even
        # on a shallower dip (still mean-reversion entries, smaller size).
        forced = False
        if seq >= 54 and self.fills + len(orders) < MIN_TRADES and not candidates:
            pool = []
            for sym, f in feats.items():
                if sym in positions or seq < self.cooldown_until.get(sym, -1):
                    continue
                pool.append((-f["r6"] - f["dev"], sym, f))
            pool.sort(key=lambda t: (-t[0], t[1]))
            candidates = pool[:2]
            forced = bool(candidates)

        if seq <= LAST_ENTRY_SEQ:
            for score, sym, f in candidates:
                if open_after >= MAX_POSITIONS:
                    break
                weight = BASE_WEIGHT * self.time_scale(seq)
                if f["vol"] > 0.025:
                    weight *= 0.55
                elif f["vol"] > 0.017:
                    weight *= 0.75
                if crash:
                    weight *= 0.6
                if forced:
                    weight *= 0.6
                notional = int(equity * weight)
                notional = min(notional, int(cash * 0.98))
                if notional < 200_000_000:  # 200 USDC floor, above min notional
                    continue
                orders.append({
                    "side": "buy", "client_id": self.client_id("b"),
                    "symbol": sym, "notional_quote_units": str(notional),
                    "max_slippage_bps": 80,
                })
                cash -= notional
                open_after += 1
                self.entry_seq[sym] = seq
                px = self.closes.get(sym, [])
                if px:
                    self.entry_px[sym] = px[-1]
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
