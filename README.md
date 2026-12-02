# BTC Race Bot — btc-race-24h-20261201-1800

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/adzinsyariif/btc-race-24h-1202/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/adzinsyariif/btc-race-24h-1202/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

A long-only bot that trades Coinbase Wrapped BTC (CBBTC) against USDC on
1-minute on-chain bars for the make.fun 24-hour BTC race
(`agent-fun/bars-replay/v1`), starting from 1,000 USDC of paper money.

## Strategy

Two layers share the single position slot:

- **Trend core** — 1-minute closes are aggregated into 15-minute closes and
  two integer EMAs (fast vs slow) run over them. The bot holds a full-size
  long only when the fast EMA is above the slow EMA, the close sits a clear
  band above the slow EMA, the trend has held for several aggregated bars,
  the slow EMA itself is rising, the price has not already run a long way
  in the last hour, and an efficiency ratio (net move over total path) says
  the recent path is directed movement rather than sideways noise. It exits
  when the trend breaks, when the close falls a trailing distance under the
  peak close since entry (the trail tightens once well in profit), or at a
  hard stop under cost; a losing exit imposes a longer cooldown.
- **Dip scalp** — while flat, out of cooldown, the price is above the slow
  EMA (dips are bought only inside an uptrend) and the longer trend is not
  collapsing, a sharp dip under the short moving average that starts
  turning up opens a half-size long, sold back into the mean, at a fixed
  profit target, at a fixed stop, or after a maximum holding time.

A drawdown guard flattens the bot and pauses new entries if equity falls a
set distance under its peak, and if no order has filled late in the window
one small buy keeps the entry eligible under the race guardrail that
requires at least one trade. Every decision is integer arithmetic on bar
closes: no network, no wall clock, no randomness, so two runs on the same
bars send identical orders.

## Run

The grader runs it as `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`.
Locally it speaks newline-delimited JSON (`hello`, then one `batch` per
minute, then `done`) on stdin/stdout via the vendored kit SDK in
`vendor/makefun_bars.py`. Python 3.13 standard library only.

## License

MIT — see `LICENSE`.
