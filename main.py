"""BTC race bot for make.fun btc-race-24h-20261201-1800 (agent-fun/bars-replay/v1).

Trades CBBTC against USDC on 1-minute bars with 1,000 USDC of paper money,
long only. Draft 1: a trend core. Two integer EMAs of the close (fast and
slow) gate a full-size long position: the bot buys when the fast EMA is above
the slow EMA and the close is above both, and sells the whole position when
the trend breaks, when the close falls a trailing distance under the highest
close seen since entry, or when the position is worth a hard-stop distance
under its cost. All decisions are integer arithmetic on the bar closes, so
two executions on the same bars send the same orders. No network, no wall
clock, no randomness.

Run by the grader as: python3 -P -s /bot/main.py  (PYTHONHASHSEED=0)
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10000
SCALE = 1024  # fixed-point scale for the integer EMAs

# Trend core parameters (spans in bars, distances in bps of price).
FAST_SPAN = 24
SLOW_SPAN = 96
MIN_BARS = 96          # bars of history before the first entry
EXIT_BAND_BPS = 10     # close this far under the slow EMA also breaks the trend
TRAIL_BPS = 80         # trailing stop under the peak close since entry
HARD_STOP_BPS = 120    # sell if worth this far under cost
MAX_SLIPPAGE_BPS = 200


class TrendBot:
    def __init__(self):
        self.bars = 0
        self.ema_fast = None  # scaled by SCALE
        self.ema_slow = None
        self.peak_close = None  # highest close while a position is open

    def _step_ema(self, ema, span, close):
        target = close * SCALE
        if ema is None:
            return target
        return ema + (target - ema) * 2 // (span + 1)

    def on_batch(self, state, batch):
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.bars += 1
        self.ema_fast = self._step_ema(self.ema_fast, FAST_SPAN, close)
        self.ema_slow = self._step_ema(self.ema_slow, SLOW_SPAN, close)
        if state.warming_up:
            return []

        held = state.positions.get(SYMBOL)
        if held is not None and held.qty > 0:
            if self.peak_close is None or close > self.peak_close:
                self.peak_close = close
            value = state.value(SYMBOL, held.qty)
            trend_broken = (
                self.ema_fast < self.ema_slow
                or close * SCALE * BPS < self.ema_slow * (BPS - EXIT_BAND_BPS)
            )
            trailed = (
                self.peak_close is not None
                and close * BPS < self.peak_close * (BPS - TRAIL_BPS)
            )
            stopped = value * BPS < held.cost * (BPS - HARD_STOP_BPS)
            if trend_broken or trailed or stopped:
                self.peak_close = None
                return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        self.peak_close = None
        if self.bars < MIN_BARS:
            return []
        trend_up = (
            self.ema_fast > self.ema_slow
            and close * SCALE > self.ema_slow
            and close * SCALE > self.ema_fast
        )
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if trend_up and state.cash >= min_notional:
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": state.cash,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


_bot = TrendBot()
makefun_bars.run(_bot.on_batch)
