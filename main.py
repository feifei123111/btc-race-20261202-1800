"""Trend-following cbBTC bot for the make.fun 24h BTC race (btc-race-24h-20261130-0200).

Strategy in one paragraph: costs on this venue are heavy (4 bps fee + 2 bps
slippage + constant-product impact that grows with order size), so the bot
trades rarely and only when a trend is clearly established. It follows a
fast/slow EMA spread on 1-minute closes, confirms with medium-term momentum
and a volatility ceiling, sizes each entry at a fixed fraction of equity
(large enough to matter, small enough to keep impact near 10 bps a side),
and leaves on a trend break, a trailing stop, or a hard stop. An equity
drawdown breaker flattens everything and parks the bot if the day goes
wrong. Everything is a deterministic function of the bars seen so far:
no clock, no randomness, no files, no network.

Optimisation round (same day, before entries closed): a parameter sweep
over the dev window plus 36 synthetic regime windows (uptrend, downtrend,
chop, high volatility, crash, pump; six seeds each) tightened the exits
(trailing stop 1.4% -> 1.0%, spread exit 0.02% -> 0.15%), lowered the
volatility ceiling (0.12% -> 0.10%) so entries wait for calmer tape, and
made the bot stop after a single losing round trip instead of two. On
the dev window that lifts net PnL from +3.76 to +6.09 USDC at a lower
max drawdown (0.80% vs 0.88%), and across the synthetic suite it cuts
the worst window from about -18 to about -9 USDC.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"

# --- strategy parameters (minutes are 1-minute bars) -----------------------
EMA_FAST = 40            # fast EMA length
EMA_SLOW = 240           # slow EMA length
MOMENTUM_BARS = 120      # lookback for the momentum confirmation
VOL_BARS = 120           # lookback for the volatility estimate
ENTRY_SPREAD = 0.0032    # min (EMA_FAST - EMA_SLOW) / price to enter
EXIT_SPREAD = 0.0015     # exit when the spread falls to this or below
ENTRY_MOMENTUM = 0.0090  # min price change over MOMENTUM_BARS to enter
MAX_VOL = 0.0010         # skip entries when 1-minute return stdev is above this
POSITION_FRACTION = 0.70 # share of equity spent on one entry
TRAIL_STOP = 0.010       # exit if close falls this far below the peak close since entry
HARD_STOP = 0.009        # exit if close falls this far below the entry reference close
COOLDOWN_BARS = 90       # bars to wait after an exit before entering again
MAX_ENTRIES = 3          # hard cap on entries per window: costs punish churn
MAX_LOSSES = 1           # stop entering after this many losing round trips
BREAKER_DRAWDOWN = 0.06  # flatten and halt for the day at this equity drawdown
MAX_SLIPPAGE_BPS = 1500  # generous: fills normally land within ~30 bps of the close
MIN_NOTIONAL = 1_000_000 # 1 USDC in quote units (the venue minimum)


class Strategy:
    """All mutable bot state; rebuilt from scratch on every hello."""

    def __init__(self):
        self.closes = []          # every CBBTC close seen, as ints (price_scale units)
        self.ema_fast = None
        self.ema_slow = None
        self.peak_close = None    # highest close since the current entry was decided
        self.entry_ref = None     # close at the bar the current entry was decided on
        self.cooldown_until = -1  # first seq at which a new entry is allowed
        self.peak_equity = None   # highest equity seen (quote units)
        self.halted = False       # drawdown breaker latch
        self.entries_used = 0     # entries taken so far this window
        self.losses = 0           # losing round trips so far this window
        self.entry_equity = None  # equity when the current entry was decided

    # -- indicator helpers ---------------------------------------------------
    def _update_indicators(self, close):
        self.closes.append(close)
        kf = 2.0 / (EMA_FAST + 1)
        ks = 2.0 / (EMA_SLOW + 1)
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            self.ema_fast += kf * (close - self.ema_fast)
            self.ema_slow += ks * (close - self.ema_slow)

    def _volatility(self):
        """Stdev of the last VOL_BARS 1-minute log returns (0.0 while warming up)."""
        n = len(self.closes)
        if n < VOL_BARS + 1:
            return 0.0
        import math

        rets = []
        window = self.closes[-(VOL_BARS + 1):]
        for prev, cur in zip(window, window[1:]):
            rets.append(math.log(cur / prev))
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def _momentum(self):
        """Price change over MOMENTUM_BARS, or None while there is not enough history."""
        if len(self.closes) < MOMENTUM_BARS + 1:
            return None
        return self.closes[-1] / self.closes[-MOMENTUM_BARS - 1] - 1.0


_S = Strategy()


def on_hello(state):
    global _S
    _S = Strategy()
    _S.peak_equity = state.equity


def on_batch(state, batch):
    s = _S
    # Fold this batch's CBBTC bar (if any) into the indicators.
    bar = None
    for b in batch["bars"]:
        if b["symbol"] == SYMBOL:
            bar = b
    if bar is not None:
        s._update_indicators(int(bar["c"]))
    if state.warming_up or bar is None:
        return []

    close = int(bar["c"])
    price = float(close)
    holding = state.positions.get(SYMBOL)
    held_qty = holding.qty if holding is not None else 0

    # Equity drawdown breaker: track the peak, flatten and park on a bad day.
    if s.peak_equity is None or state.equity > s.peak_equity:
        s.peak_equity = state.equity
    if (
        not s.halted
        and s.peak_equity
        and state.equity < s.peak_equity * (1.0 - BREAKER_DRAWDOWN)
    ):
        s.halted = True
        if held_qty > 0:
            return [_sell_all(state, held_qty)]
        return []
    if s.halted:
        return []

    spread = (s.ema_fast - s.ema_slow) / price if s.ema_slow else 0.0

    if held_qty > 0:
        # Manage the open position: peak tracking, stops, trend break.
        if s.peak_close is None or close > s.peak_close:
            s.peak_close = close
        exit_now = False
        if s.peak_close is not None and close < s.peak_close * (1.0 - TRAIL_STOP):
            exit_now = True
        if s.entry_ref is not None and close < s.entry_ref * (1.0 - HARD_STOP):
            exit_now = True
        if len(s.closes) >= EMA_SLOW and spread <= EXIT_SPREAD:
            exit_now = True
        if exit_now:
            if s.entry_equity is not None and state.equity < s.entry_equity:
                s.losses += 1
            s.peak_close = None
            s.entry_ref = None
            s.entry_equity = None
            s.cooldown_until = state.seq + COOLDOWN_BARS
            return [_sell_all(state, held_qty)]
        return []

    # Flat: look for an entry once the slow EMA is meaningful.
    if len(s.closes) < EMA_SLOW + 10:
        return []
    if state.seq < s.cooldown_until:
        return []
    if s.entries_used >= MAX_ENTRIES or s.losses >= MAX_LOSSES:
        return []
    momentum = s._momentum()
    if momentum is None:
        return []
    if spread <= ENTRY_SPREAD or momentum <= ENTRY_MOMENTUM:
        return []
    if s._volatility() > MAX_VOL:
        return []
    notional = int(min(state.cash, POSITION_FRACTION * state.equity))
    if notional < MIN_NOTIONAL:
        return []
    s.entry_ref = close
    s.peak_close = close
    s.entry_equity = state.equity
    s.entries_used += 1
    return [
        {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
    ]


def _sell_all(state, qty):
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": qty,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
