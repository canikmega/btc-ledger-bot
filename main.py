# BTC Ledger bot: diversified buy-and-hold with a loose crash guard.
#
# Honest finding from testing (see BUILD_NOTES.md): short-horizon
# cross-sectional momentum and mean reversion both LOST money after the
# 0.3% fee in every walk-forward split of the practice window, while
# simply buying the three assets and holding them gained, because the
# whole practice window drifted up ~7-10% against BTC. This bot therefore
# does not pretend to time 15-minute moves: on each asset's first line it
# buys BUY_PCT (33%) of total holdings, holds to the closing sale, and
# only exits early if estimated equity falls SHOCK_DD (4%) below its
# recent rolling peak or an asset falls STOP (6%) below its peak since
# entry -- neither guard fired anywhere in the practice window, so they
# are crash insurance for the unseen final window, not fitted triggers.
# Momentum / revert / regime variants are kept in this same file (MODE)
# for research; the default is holddiv.
#
# Determinism: no randomness, no wall-clock, no network, no environment
# reads. State is updated only from the candle lines, in line order, with
# fixed asset order ETH/SOL/RAY as sent. All money arithmetic mirrors the
# house engine exactly (integer pBTC, floor division, 9970/10000 fee).
# Prices are compared as integers; signals use float log-returns computed
# from those integers in a fixed order, which is deterministic in CPython.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON line in per candle, exactly
# one JSON decision line out per line, flushed, until stdin closes.
# The grader runs `python3 -P -s /bot/main.py` with this directory at /bot.

import json
import math
import sys

PBTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
STEP_MS = 15 * 60_000
ASSETS = ("ETH", "SOL", "RAY")

# --- Strategy parameters (chosen by walk-forward validation; see BUILD_NOTES.md) ---
# Default mode is "holddiv": buy a diversified basket once and hold it.
# Short-horizon momentum and mean-reversion variants were both tested and
# LOST money after fees in every split (see BUILD_NOTES.md); the practice
# window's only durable edge was its broad upward drift in all three
# assets against BTC, so this bot bets on that drift with minimum churn
# and a loose crash guard, rather than pretending to time 15-minute moves.
MODE = "holddiv"      # "holddiv": diversified buy-and-hold + crash guard; "momentum"/"revert"/"regime" kept for research
REGIME_MIN = 0.0       # regime mode: mean trailing log-return above this to stay invested
LOOKBACK = 32          # trailing-return window, in 15-min steps (8 hours)
SHORT_LOOKBACK = 4     # 1 hour, for exit/reversal gating
ENTER_Z = 0.8          # cross-sectional z-score needed to enter (momentum/revert modes)
EXIT_Z = 0.0           # exit when z-score falls to/below this (momentum/revert modes)
BUY_PCT = 33           # percent of total holdings per entry
STOP = 0.06            # exit if close falls 6% below peak since entry
SHOCK_DD = 0.04        # portfolio shock guard: 4% below rolling equity peak
COOLDOWN = 288         # holddiv: after a shock, do not re-enter for the rest of the window
MIN_STD = 0.002        # floor on cross-sectional return std (log units)
SHORT_GATE = -0.004    # do not enter / hold through a -0.4% short return


def after_fee(x):
    return (x * 9970) // 10000


def value(qty, price):
    return (qty * price) // QTY_PER_UNIT


class Bot:
    def __init__(self, lookback=LOOKBACK, short_lookback=SHORT_LOOKBACK,
                 enter_z=ENTER_Z, exit_z=EXIT_Z, buy_pct=BUY_PCT, stop=STOP,
                 shock_dd=SHOCK_DD, cooldown=COOLDOWN, min_std=MIN_STD,
                 short_gate=SHORT_GATE, mode=MODE, regime_min=REGIME_MIN):
        self.mode = mode
        self.regime_min = regime_min
        self.dir = -1 if mode == "revert" else 1
        self.lookback = lookback
        self.short_lookback = short_lookback
        self.enter_z = enter_z
        self.exit_z = exit_z
        self.buy_pct = buy_pct
        self.stop = stop
        self.shock_dd = shock_dd
        self.cooldown = cooldown
        self.min_std = min_std
        self.short_gate = short_gate
        self.hist = {a: [] for a in ASSETS}
        self.qty = {a: 0 for a in ASSETS}
        self.btc = PBTC
        self.latest = {}
        # asset -> (side, amount, decided_t); amount is spend (buy) or qty (sell)
        self.pending = {}
        self.peak_price = {}
        self.first_t = None
        self.entered = set()  # holddiv: assets already bought once
        # Rolling equity peak for the shock guard only: the all-time peak
        # must NOT be used here, because flat BTC equity below an old peak
        # would re-trigger the guard on every line forever and lock the
        # bot out. The score's own drawdown is still read off the full
        # curve by the grader.
        self.eq_hist = []
        self.shock_until = -1

    def _settle(self, asset, t, op):
        p = self.pending.pop(asset, None)
        if p is None:
            return
        side, amount, pt = p
        if t != pt + STEP_MS:
            return  # rejected (no candle next step): nothing changed
        if side == "buy":
            q = (after_fee(amount) * QTY_PER_UNIT) // op
            if q == 0:
                return
            self.btc -= amount
            self.qty[asset] += q
            self.peak_price[asset] = op
        else:
            gross = value(amount, op)
            self.btc += after_fee(gross)
            self.qty[asset] -= amount
            self.peak_price.pop(asset, None)

    def _equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def _trail(self, asset, lookback):
        h = self.hist[asset]
        if len(h) <= lookback:
            return None
        return math.log(h[-1] / h[-1 - lookback])

    def decide(self, line):
        hold = {"action": "hold"}
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return hold
        if not isinstance(c, dict):
            return hold
        asset, t = c.get("asset"), c.get("t")
        open_, close = c.get("open"), c.get("close")
        if asset not in self.hist or type(t) is not int:
            return hold
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return hold
        if len(open_) > 20 or len(close) > 20:
            return hold
        op, cl = int(open_), int(close)
        if self.first_t is None:
            self.first_t = t
        step = (t - self.first_t) // STEP_MS
        self._settle(asset, t, op)
        self.latest[asset] = cl
        self.hist[asset].append(cl)
        if asset in self.peak_price and cl > self.peak_price[asset]:
            self.peak_price[asset] = cl

        eq = self._equity()
        self.eq_hist.append(eq)
        if len(self.eq_hist) > 96:  # last 32 steps x 3 lines
            del self.eq_hist[0:len(self.eq_hist) - 96]
        recent_peak = max(self.eq_hist)
        if step > self.shock_until and eq < recent_peak * (1.0 - self.shock_dd):
            self.shock_until = step + self.cooldown
            self.eq_hist = [eq]  # reset the rolling peak after a shock

        held = self.qty[asset] > 0
        if asset in self.pending:
            return hold

        if self.mode == "holddiv":
            # Diversified buy-and-hold: buy each asset once, on its first
            # line, and then hold it. The only exits are the crash guard
            # (shock) and the per-asset stop; neither fired in practice.
            if held:
                if (step <= self.shock_until
                        or (asset in self.peak_price
                            and cl < self.peak_price[asset] * (1.0 - self.stop))):
                    qty = self.qty[asset]
                    self.pending[asset] = ("sell", qty, t)
                    return {"action": "sell", "pct": 100}
                return hold
            if asset in self.entered or step <= self.shock_until:
                return hold
            self.entered.add(asset)
            pct = self.buy_pct
            pending_spend = sum(
                amt for (side, amt, _pt) in self.pending.values() if side == "buy")
            affordable = self.btc - pending_spend
            want = (eq * pct) // 100
            if want > affordable:
                pct = (affordable * 100) // eq if eq > 0 else 0
                if pct < 20:
                    return hold
                want = (eq * pct) // 100
            self.pending[asset] = ("buy", want, t)
            return {"action": "buy", "pct": int(pct)}

        rets = {}
        for a in ASSETS:
            r = self._trail(a, self.lookback)
            if r is None:
                return hold
            rets[a] = r
        mean = sum(rets.values()) / 3.0
        var = sum((v - mean) ** 2 for v in rets.values()) / 3.0
        denom = max(math.sqrt(var), self.min_std)
        z = {a: (rets[a] - mean) / denom for a in ASSETS}
        short = self._trail(asset, self.short_lookback)
        if short is None:
            return hold

        if held:
            regime_off = (self.mode == "regime" and mean <= self.regime_min)
            signal_exit = (self.mode != "regime"
                           and (z[asset] * self.dir <= self.exit_z
                                or short * self.dir < self.short_gate))
            if (regime_off or signal_exit
                    or step <= self.shock_until
                    or (asset in self.peak_price
                        and cl < self.peak_price[asset] * (1.0 - self.stop))):
                qty = self.qty[asset]
                self.pending[asset] = ("sell", qty, t)
                return {"action": "sell", "pct": 100}
            return hold

        if step <= self.shock_until:
            return hold
        if self.mode == "regime":
            if mean > self.regime_min and rets[asset] > 0:
                pct = self.buy_pct
                pending_spend = sum(
                    amt for (side, amt, _pt) in self.pending.values() if side == "buy")
                affordable = self.btc - pending_spend
                want = (eq * pct) // 100
                if want > affordable:
                    pct = (affordable * 100) // eq if eq > 0 else 0
                    if pct < 20:
                        return hold
                    want = (eq * pct) // 100
                self.pending[asset] = ("buy", want, t)
                return {"action": "buy", "pct": int(pct)}
            return hold
        if (rets[asset] * self.dir > 0 and z[asset] * self.dir >= self.enter_z
                and short * self.dir > self.short_gate):
            pending_spend = sum(
                amt for (side, amt, _pt) in self.pending.values() if side == "buy")
            affordable = self.btc - pending_spend
            pct = self.buy_pct
            want = (eq * pct) // 100
            if want > affordable:
                pct = (affordable * 100) // eq if eq > 0 else 0
                if pct < 20:
                    return hold
                want = (eq * pct) // 100
            self.pending[asset] = ("buy", want, t)
            return {"action": "buy", "pct": int(pct)}
        return hold


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
