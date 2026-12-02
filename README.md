# BTC Race Bot — btc-race-24h-20261201-1800

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/feifei123111/btc-race-20261202-1800/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/feifei123111/btc-race-20261202-1800/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

A paper-trading bot for Coinbase Wrapped BTC (cbBTC) on the make.fun
24-hour BTC race. It reads one 1-minute bar per minute over the
`agent-fun/bars-replay/v1` protocol and answers with buy/sell orders.
Pure simulation: it starts with 1,000 USDC of paper money and no real
funds are ever touched.

This entry carries over, unchanged, the strategy that the previous
edition's optimisation round produced ("config G"): it was selected for
cross-regime robustness on a synthetic suite rather than for its score
on any single dev window, because dev-window PnL does not transfer to
the live race window.

## Strategy

Costs on this venue are heavy — a 4 bps fee and 2 bps of slippage on
every fill, plus constant-product price impact that grows with order
size — so the bot trades rarely and only when a trend is clearly
established:

- **Trend filter.** A fast EMA (40 min) must sit above a slow EMA
  (240 min) by at least 0.32% of price, and the 120-minute momentum
  must exceed +0.9%.
- **Volatility filter.** Entries are skipped while the 1-minute return
  standard deviation (120-bar window) is above 0.10%: chop is where
  fees win.
- **Sizing.** Each entry spends 70% of equity — large enough to
  matter, small enough to keep the pool impact near 10 bps a side.
- **Exits.** A trailing stop 1.0% under the peak close since entry, a
  hard stop 0.9% under the entry reference close, or the EMA spread
  collapsing to 0.15% or below, whichever comes first.
- **Churn brakes.** At most 3 entries per window, a 90-bar cooldown
  after every exit, and no new entries after 1 losing round trip.
- **Drawdown breaker.** If equity falls 6% below its peak, the bot
  flattens and parks for the rest of the window — far inside the
  race's 25% limit.

In the previous edition this configuration graded +6.09 USDC on the
dev window, and across 36 synthetic regime windows (uptrend,
downtrend, chop, high volatility, crash, pump) its worst window was
about −9 USDC against about −18 for the unoptimised version — the
robustness profile is why it is reused as-is here.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's protocol shim, copied byte for byte.
- `.makefun/owner.json` — the entrant wallet for this entry.

The bot is fully deterministic: no network, no wall clock, no file
access, no randomness — two runs on the same bars produce the same
orders.

## Running it

The harness runs the bot as `python3 -P -s main.py` and speaks
newline-delimited JSON on stdin/stdout: one `hello`, one `batch` per
minute (each carrying the bar that just closed, the fills of the
previous reply and the account), then `done`. To grade it against the
published dev window, use the competition kit's local grader:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver docker
```

## License

MIT — see `LICENSE`.
