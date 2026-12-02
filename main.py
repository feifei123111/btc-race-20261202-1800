"""Trend-following bot for the make.fun BTC 24h race (edition 20261201-1800).

One idea, applied patiently: only ride moves that are already established.
A long entry needs the fast average clearly above the slow one, real
momentum behind it, and a calm tape; anything less pays the ~26 bps
round-trip cost for nothing. Exits are mechanical (spread fade, trailing
stop, hard stop), entries are capped, and a drawdown breaker ends the
day before a bad window can compound.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars as sdk

SYMBOL = "CBBTC"

FAST_LEN = 40        # fast EMA length in bars
SLOW_LEN = 240       # slow EMA length in bars
MOM_LOOKBACK = 120   # bars over which momentum is measured
VOL_LOOKBACK = 120   # bars of 1-minute returns feeding the volatility gauge

SPREAD_IN = 0.0032   # (fast - slow) / price needed to enter
SPREAD_OUT = 0.0015  # spread at or below this closes the position
MOM_IN = 0.0090      # minimum relative move over MOM_LOOKBACK to enter
VOL_MAX = 0.0010     # skip entries when return stdev is above this

SIZE = 0.70          # share of equity one entry may spend
TRAIL = 0.010        # exit if close falls this far under the peak close held
STOP = 0.009         # exit if close falls this far under the entry close
COOLDOWN = 90        # bars to sit out after an exit
ENTRY_LIMIT = 3      # hard cap on entries for the whole window
LOSS_LIMIT = 1       # one losing round trip ends new entries
BREAKER_DD = 0.06    # equity drawdown that flattens and halts the bot
SLIPPAGE_BPS = 1500  # order slippage cap (fills normally land far inside)
MIN_QUOTE = 1_000_000  # venue minimum order: 1 USDC in quote units


class RaceBot:
    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.holding = False
        self.entry_close = 0.0
        self.peak_close = 0.0
        self.equity_at_entry = 0
        self.entries = 0
        self.losses = 0
        self.bars_since_exit = COOLDOWN  # the first entry need not wait
        self.peak_equity = 0
        self.halted = False
        self.buy_pending = 0   # batches since a buy was sent, 0 = none
        self.sell_pending = False

    # -- indicator helpers -------------------------------------------------
    def _push_close(self, price):
        self.closes.append(price)
        if self.ema_fast is None:
            self.ema_fast = price
            self.ema_slow = price
            return
        a_fast = 2.0 / (FAST_LEN + 1)
        a_slow = 2.0 / (SLOW_LEN + 1)
        self.ema_fast += a_fast * (price - self.ema_fast)
        self.ema_slow += a_slow * (price - self.ema_slow)

    def _momentum(self):
        if len(self.closes) <= MOM_LOOKBACK:
            return 0.0
        base = self.closes[-1 - MOM_LOOKBACK]
        return self.closes[-1] / base - 1.0 if base else 0.0

    def _volatility(self):
        if len(self.closes) <= VOL_LOOKBACK:
            return 0.0
        window = self.closes[-1 - VOL_LOOKBACK:]
        rets = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return var ** 0.5

    def _spread(self, price):
        # Relative distance between the two averages: the trend gauge every
        # entry and exit below is priced against.
        if not price or self.ema_fast is None or self.ema_slow is None:
            return 0.0
        return (self.ema_fast - self.ema_slow) / price

    # -- order helpers -----------------------------------------------------
    def _sell_all(self, state):
        pos = state.positions.get(SYMBOL)
        if pos is None or pos.qty <= 0:
            return []
        self.sell_pending = True
        return [{
            "side": "sell",
            "symbol": SYMBOL,
            "qty": pos.qty,
            "max_slippage_bps": SLIPPAGE_BPS,
        }]

    # -- main callback -----------------------------------------------------
    def on_batch(self, state, batch):
        # Position truth comes from the account snapshot, never from hope:
        # it absorbs fills, rejections and the harness's own flattening.
        pos = state.positions.get(SYMBOL)
        holding_now = pos is not None and pos.qty > 0
        if holding_now and not self.holding:
            self.holding = True
            self.buy_pending = 0
            self.equity_at_entry = state.equity
            ref = state.close(SYMBOL)
            self.entry_close = float(ref) if ref else 0.0
            self.peak_close = self.entry_close
        elif not holding_now and self.holding:
            self.holding = False
            self.sell_pending = False
            self.bars_since_exit = 0
            if state.equity < self.equity_at_entry:
                self.losses += 1
        if self.buy_pending:
            self.buy_pending += 1
            if self.buy_pending > 3:
                self.buy_pending = 0  # the order died unfilled; free the slot

        if state.equity > self.peak_equity:
            self.peak_equity = state.equity

        # Only bars that actually carry CBBTC move the indicators.
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        price = float(bar["c"])
        self._push_close(price)
        if not self.holding:
            self.bars_since_exit += 1

        # Drawdown breaker: flatten, then sit out the rest of the window.
        if self.peak_equity and state.equity <= self.peak_equity * (1.0 - BREAKER_DD):
            self.halted = True
            if self.holding and not self.sell_pending:
                return self._sell_all(state)
            return []
        if self.halted:
            return []

        spread = self._spread(price)

        if self.holding:
            if price > self.peak_close:
                self.peak_close = price
            exit_now = (
                spread <= SPREAD_OUT
                or price <= self.peak_close * (1.0 - TRAIL)
                or (self.entry_close and price <= self.entry_close * (1.0 - STOP))
            )
            if exit_now and not self.sell_pending:
                return self._sell_all(state)
            return []

        # Flat: look for an entry, but only with a warm, calm, trending tape.
        if self.buy_pending or self.sell_pending:
            return []
        if len(self.closes) <= SLOW_LEN or state.warming_up:
            return []
        if self.entries >= ENTRY_LIMIT or self.losses >= LOSS_LIMIT:
            return []
        if self.bars_since_exit < COOLDOWN:
            return []
        if spread < SPREAD_IN:
            return []
        if self._momentum() < MOM_IN:
            return []
        if self._volatility() > VOL_MAX:
            return []

        room = state.weight_room(SYMBOL)
        budget = int(state.equity * SIZE)
        if room is not None:
            budget = min(budget, room)
        notional = min(state.cash, budget)
        if notional < MIN_QUOTE:
            return []
        self.entries += 1
        self.buy_pending = 1
        return [{
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": SLIPPAGE_BPS,
        }]


_BOT = RaceBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    sdk.run(on_batch)
