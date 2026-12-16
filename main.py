#!/usr/bin/env python3
"""Solana hourly bars bot: cross-sectional momentum with a trend gate.

Paper trading only, for the make.fun bars-replay/v1 protocol.  The bot is
long-only (the harness forbids shorts and leverage), holds at most four
symbols at a time under the 25% weight cap, and scales its total exposure
with the breadth/momentum of the whole universe: in a broad downtrend it
mostly sits in cash (which beats buy-and-hold there), in a broad uptrend
it is fully invested in the strongest names (which is how it can beat an
equal-weight buy-and-hold).  Deterministic: no clock, no environment, no
randomness, so the two graded runs produce identical action logs.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
TOP_K = 4               # symbols held at once (4 x 25% cap = fully invested)
REBALANCE_EVERY = 12    # bars between scheduled rebalances (fees punish churn)
MAX_WEIGHT = 0.24       # stay safely under the 2500 bps cap after price moves
MIN_WEIGHT = 0.05       # drop dust targets
STOP_LOSS = -0.05       # exit a position down this much from its cost
TRAIL_STOP = 0.06       # exit after this drawdown from the peak close held
SLIPPAGE_BPS = 300      # wide enough to fill, tight enough to skip gaps
PROBE_EXPOSURE = 0.35   # exposure on the first bars, before history exists
INCUMBENT_BONUS = 0.35  # score bonus for held symbols: hysteresis vs churn
LATE_BAR = 64           # after this, no fresh entries (72h final window)
FORCE_TRADE_BAR = 40    # by here, guarantee the >=8-trade guardrail


def median(xs):
    ys = sorted(xs)
    n = len(ys)
    if n == 0:
        return 0.0
    return ys[n // 2] if n % 2 else 0.5 * (ys[n // 2 - 1] + ys[n // 2])


def ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def hourly_vol(closes):
    rets = [closes[i] / closes[i - 1] - 1.0
            for i in range(max(1, len(closes) - 24), len(closes))
            if closes[i - 1] > 0]
    if len(rets) < 3:
        return 0.006
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0025)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty, cost_quote_units)
        self.closes = {s: [] for s in self.symbols}
        self.opens = {s: [] for s in self.symbols}
        self.peak = {}               # symbol -> highest close while held
        self.seq = -1
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.pending_rebalance = False
        self.last_rebalance = -100
        self.fills = 0
        self.order_no = 0
        self.peak_equity = self.equity
        self._expo_cache = (-1, PROBE_EXPOSURE)
        self._expo_smooth = PROBE_EXPOSURE

    # -- state ----------------------------------------------------------
    def apply_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                self.opens[sym].append(int(bar["o"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account.get("positions", [])
            if int(p["qty"]) > 0
        }
        for sym in list(self.peak):
            if sym not in self.positions:
                del self.peak[sym]
        for sym in self.positions:
            close = self.close(sym)
            if close is not None:
                self.peak[sym] = max(self.peak.get(sym, close), close)

    def close(self, sym):
        hist = self.closes.get(sym) or []
        return hist[-1] if hist else None

    def position_value(self, sym):
        if sym not in self.positions:
            return 0
        qty, _cost = self.positions[sym]
        price = self.close(sym)
        if price is None:
            return 0
        meta = self.meta[sym]
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"] - self.quote_scale)
        return qty * price // scale

    # -- signals --------------------------------------------------------
    def ret(self, sym, bars):
        hist = self.closes[sym]
        if len(hist) > bars and hist[-1 - bars] > 0:
            return hist[-1] / hist[-1 - bars] - 1.0
        if hist and self.opens[sym] and self.opens[sym][0] > 0:
            # Short history: return since the first open, scaled to the
            # requested horizon so early scores stay comparable.
            raw = hist[-1] / self.opens[sym][0] - 1.0
            return raw * bars / max(1, len(hist))
        return 0.0

    def score(self, sym):
        """Volatility-adjusted blended momentum plus a trend term."""
        mom = (0.34 * self.ret(sym, 3) + 0.30 * self.ret(sym, 6)
               + 0.21 * self.ret(sym, 12) + 0.15 * self.ret(sym, 24))
        hist = [float(c) for c in self.closes[sym]]
        trend = 0.0
        if len(hist) >= 6:
            trend = hist[-1] / ema(hist, 12) - 1.0
        vol = hourly_vol(hist)
        return (mom + 0.6 * trend) / (vol * math.sqrt(6.0)), mom

    def exposure(self):
        """Total fraction of equity to deploy, from universe breadth.

        Smoothed across bars (cached per seq) so one noisy median cannot
        flip the book between fully invested and all cash.
        """
        if self._expo_cache[0] == self.seq:
            return self._expo_cache[1]
        if self.seq - self.warmup < 2:
            self._expo_cache = (self.seq, PROBE_EXPOSURE)
            return PROBE_EXPOSURE
        # Slow signals only: median 12h/24h returns and breadth above the
        # 12h EMA.  A 6h median whipsaws exposure between 0 and 1 on
        # ordinary hourly noise, and every flip pays two fees.
        med12 = median([self.ret(s, 12) for s in self.symbols])
        med24 = median([self.ret(s, 24) for s in self.symbols])
        above = 0
        for sym in self.symbols:
            hist = [float(c) for c in self.closes[sym]]
            if len(hist) >= 6 and hist[-1] > ema(hist, 12):
                above += 1
            elif self.ret(sym, 12) > 0:
                above += 1
        breadth = above / max(1, len(self.symbols))
        # Cash beats buy-and-hold in a broad downtrend; near-full
        # exposure is needed to beat it in an uptrend.  The gate sits
        # between: median 12h return of -3% -> mostly cash, +2% -> full.
        level = 0.52 + 13.0 * med12 + 5.0 * med24
        level *= 0.45 + 0.55 * breadth
        # Portfolio-level brake: after a real drawdown, halve exposure
        # until equity recovers toward its peak.
        if self.peak_equity > 0 and self.equity < 0.92 * self.peak_equity:
            level *= 0.55
        raw = max(0.0, min(1.0, level))
        # Move at most partway toward the raw reading each bar checked;
        # exposure() is only consulted on rebalance/flip bars, so this
        # is a step limit per decision, not per hour.
        self._expo_smooth += max(-0.35, min(0.35, raw - self._expo_smooth))
        self._expo_cache = (self.seq, self._expo_smooth)
        return self._expo_smooth

    def targets(self):
        """symbol -> target weight of equity for this rebalance."""
        ranked = sorted(
            ((self.score(s)[0] + (INCUMBENT_BONUS if s in self.positions else 0.0),
              self.score(s)[1], s) for s in self.symbols
             if self.close(s) is not None),
            reverse=True,
        )
        expo = self.exposure()
        if expo < 0.04:
            return {}
        # After the probe phase, only buy names with positive momentum:
        # in a falling universe the least-bad name is still falling.  In
        # a strong tape (high exposure) a shallow dip is still buyable.
        if self.seq - self.warmup < 6:
            floor = -1.0
        elif expo > 0.45:
            floor = -0.015
        else:
            floor = 0.0
        picks = [(sc, mom, s) for sc, mom, s in ranked[:TOP_K]
                 if mom > floor or sc > 0.6]
        if not picks:
            return {}
        # Softmax over scores, then cap and renormalise to the exposure.
        top = picks[0][0]
        # Tempered softmax: raw score gaps (huge on the first bars, when
        # volatility is barely measured) must not collapse the book into
        # a single name.
        raw = {s: math.exp(max(-1.2, min(0.0, (sc - top) / 1.5)))
               for sc, _m, s in picks}
        total = sum(raw.values())
        weights = {}
        for _sc, _mom, sym in picks:
            w = min(MAX_WEIGHT, expo * raw[sym] / total)
            if w >= MIN_WEIGHT:
                weights[sym] = w
        # If capping left cash idle in a strong tape, top up the leaders.
        room = expo - sum(weights.values())
        for _sc, _mom, sym in picks:
            if room <= 0.005 or sym not in weights:
                continue
            add = min(room, MAX_WEIGHT - weights[sym])
            if add > 0:
                weights[sym] += add
                room -= add
        return weights

    # -- orders ---------------------------------------------------------
    def order_id(self, sym):
        self.order_no += 1
        return "o%d-%s" % (self.order_no, sym.lower())

    def sell_order(self, sym, qty):
        return {"side": "sell", "client_id": self.order_id(sym),
                "symbol": sym, "qty": str(int(qty)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def decide(self):
        if self.seq < self.warmup:
            return []
        orders = []

        # 1) Hard exits first, checked every bar.
        stopped = set()
        for sym, (qty, cost) in sorted(self.positions.items()):
            value = self.position_value(sym)
            close = self.close(sym)
            peak = self.peak.get(sym)
            if cost > 0 and value < cost * (1.0 + STOP_LOSS):
                stopped.add(sym)
            elif peak and close and close < peak * (1.0 - TRAIL_STOP):
                stopped.add(sym)
        for sym in sorted(stopped):
            orders.append(self.sell_order(sym, self.positions[sym][0]))
        if orders:
            # Re-enter (if still warranted) next bar, once proceeds land.
            self.pending_rebalance = True
            return orders

        # 2) Scheduled rebalance, a deferred one, or the trade-count guard.
        since_start = self.seq - self.warmup
        scheduled = since_start % REBALANCE_EVERY == 0
        need_trades = (since_start >= FORCE_TRADE_BAR and self.fills < 10)
        # A deferred rebalance runs once, on the bar after its sells; a
        # scheduled one never runs within 3 bars of the previous, so the
        # bot cannot churn itself to death on fees.
        deferred = self.pending_rebalance
        # Between scheduled rebalances, only de-risking acts early: when
        # the tape turns strongly negative, cut exposure without waiting
        # for the schedule.  (Scaling up early just chases bounces.)
        invested = (sum(self.position_value(s) for s in self.positions)
                    / max(1, self.equity))
        flip = False
        if since_start % 3 == 0 and self.seq - self.last_rebalance >= 3:
            flip = self.exposure() < 0.15 and invested > 0.35
        if not (deferred or need_trades or flip
                or (scheduled and self.seq - self.last_rebalance >= 3)):
            return []
        self.pending_rebalance = False
        self.last_rebalance = self.seq

        weights = self.targets()
        if since_start >= LATE_BAR:
            # Late in the window only trim/exit; a fresh entry would pay
            # two fees for a few bars of exposure.
            weights = {s: w for s, w in weights.items() if s in self.positions}

        equity = max(1, self.equity)
        sells, buys = [], []
        for sym, (qty, _cost) in sorted(self.positions.items()):
            target_value = weights.get(sym, 0.0) * equity
            value = self.position_value(sym)
            if target_value <= 0:
                sells.append(self.sell_order(sym, qty))
            elif value > target_value * 1.4 and value - target_value > 0.03 * equity:
                sell_qty = int(qty * (value - target_value) / max(1, value))
                if sell_qty > 0:
                    sells.append(self.sell_order(sym, sell_qty))
        cash_left = self.cash
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        for sym, weight in sorted(weights.items(), key=lambda kv: -kv[1]):
            target_value = weight * equity
            value = self.position_value(sym)
            gap = target_value - value
            if gap < max(0.025 * equity, 0.3 * target_value):
                continue
            notional = int(min(gap, cash_left * 0.995,
                               MAX_WEIGHT * equity - value))
            if notional < min_notional:
                continue
            buys.append({"side": "buy", "client_id": self.order_id(sym),
                         "symbol": sym,
                         "notional_quote_units": str(notional),
                         "max_slippage_bps": SLIPPAGE_BPS})
            cash_left -= notional
        if buys and cash_left < 0.02 * equity and sells:
            # Buys were cash-limited while sells are in flight: revisit
            # next bar when the proceeds have landed.
            self.pending_rebalance = True
        elif sells and not buys and weights:
            self.pending_rebalance = True
        return (sells + buys)[: int(self.hello["caps"]["max_orders_per_bar"])]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            reply = {"type": "reply", "seq": bot.seq, "orders": bot.decide()}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
