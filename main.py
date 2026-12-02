"""BTC race bot for make.fun btc-race-24h-20261201-1800 (agent-fun/bars-replay/v1).

Trades CBBTC against USDC on 1-minute bars with 1,000 USDC of paper money,
long only. Two layers share the single position slot:

- Trend core: the bot aggregates 1-minute closes into 15-minute closes and
  runs two integer EMAs (fast and slow) over them. When the fast EMA is above
  the slow EMA and the close is above the slow EMA it holds a full-size long;
  it exits when a 15-minute close breaks under the slow EMA, when the fast
  EMA falls under the slow EMA, when the close trails a set distance under
  the peak close since entry, or at a hard stop under cost. The slow,
  aggregated trend keeps 1-minute noise from churning the position: every
  round trip pays fees, slippage and pool impact, so the core trades rarely
  and only for moves far larger than that cost.
- Dip scalp: while flat, out of cooldown, and the 15-minute trend is not
  collapsing, a sharp dip under the 30-bar mean that starts turning up opens
  a half-size long. It is sold back at the mean, at a fixed profit target, at
  a fixed stop, after a maximum holding time, or if the trend turns down.

A drawdown guard flattens the bot and pauses entries if equity falls a set
distance under its peak. Cooldowns after exits stop immediate re-entry churn.
All decisions are integer arithmetic on bar closes and fill reports, so two
executions on the same bars send the same orders. No network, no wall clock,
no randomness.

Run by the grader as: python3 -P -s /bot/main.py  (PYTHONHASHSEED=0)
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10000
SCALE = 1024  # fixed-point scale for the integer EMAs

# --- Trend core (on aggregated 15-minute closes) ---
AGG = 15               # 1-minute bars per aggregated bar
FAST_SPAN = 6          # aggregated bars (1.5 h)
SLOW_SPAN = 16         # aggregated bars (4 h)
MIN_AGG = 16           # aggregated bars before the first core entry
EXIT_BAND_BPS = 15     # 15m close this far under slow EMA breaks the trend
TRAIL_BPS = 150        # trailing stop under the peak close since entry
HARD_STOP_BPS = 200    # sell if worth this far under cost
CORE_COOLDOWN = 30     # 1-minute bars to wait after a core exit

# --- Dip scalp (on 1-minute closes) ---
SMA_BARS = 30
DIP_BPS = 40           # buy when close is this far under the SMA
SCALP_FRAC_BPS = 5000  # half of cash
SCALP_TP_BPS = 55      # take profit this far over the entry fill price
SCALP_STOP_BPS = 45    # stop this far under the entry fill price
SCALP_MAX_BARS = 120   # longest a scalp may run
SCALP_COOLDOWN = 10    # bars to wait after a scalp exit
TREND_DOWN_BPS = 20    # fast EMA this far under slow EMA = trend down

# --- Drawdown guard ---
DD_GUARD_BPS = 500     # flatten if equity falls 5% under its peak
DD_COOLDOWN = 180      # bars to stay out after the guard fires

MAX_SLIPPAGE_BPS = 200


class RaceBot:
    def __init__(self):
        self.bars = 0
        self.closes = []          # recent 1-minute closes (ints)
        self.ema_fast = None      # scaled by SCALE, over aggregated closes
        self.ema_slow = None
        self.agg_count = 0
        self.last_agg_close = None
        self.mode = None          # "core" or "scalp" for the open position
        self.pending_mode = None  # mode of a buy sent but not yet filled
        self.entry_price = None   # fill price of the open position
        self.entry_bar = None
        self.peak_close = None    # highest close while a position is open
        self.cooldown_until = -1  # no entries while bars <= this
        self.peak_equity = None

    def _step_ema(self, ema, span, close):
        target = close * SCALE
        if ema is None:
            return target
        return ema + (target - ema) * 2 // (span + 1)

    def _trend_up(self, close):
        return (
            self.ema_fast is not None
            and self.ema_slow is not None
            and self.ema_fast > self.ema_slow
            and close * SCALE > self.ema_slow
        )

    def _trend_down(self):
        return (
            self.ema_fast is not None
            and self.ema_slow is not None
            and self.ema_fast * BPS < self.ema_slow * (BPS - TREND_DOWN_BPS)
        )

    def _sell_all(self, held):
        return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def on_batch(self, state, batch):
        # Track fills first: they confirm or clear the pending entry mode.
        for f in batch["fills"]:
            if f["symbol"] != SYMBOL or f["status"] != "filled":
                continue
            if f["side"] == "buy":
                self.mode = self.pending_mode or "core"
                self.entry_price = int(f["price"])
                self.entry_bar = self.bars
                self.peak_close = None
            elif f["side"] == "sell":
                self.mode = None
                self.entry_price = None
                self.entry_bar = None
                self.peak_close = None
            self.pending_mode = None
        if self.pending_mode is not None and SYMBOL not in state.positions:
            # A buy was sent last batch and no position appeared: rejected.
            self.pending_mode = None

        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.bars += 1
        self.closes.append(close)
        if len(self.closes) > 240:
            self.closes.pop(0)
        if self.bars % AGG == 0:
            self.agg_count += 1
            self.last_agg_close = close
            self.ema_fast = self._step_ema(self.ema_fast, FAST_SPAN, close)
            self.ema_slow = self._step_ema(self.ema_slow, SLOW_SPAN, close)
        if state.warming_up:
            return []

        # Drawdown guard on marked equity.
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        held = state.positions.get(SYMBOL)
        if state.equity * BPS < self.peak_equity * (BPS - DD_GUARD_BPS):
            self.peak_equity = state.equity
            self.cooldown_until = self.bars + DD_COOLDOWN
            if held is not None and held.qty > 0:
                return self._sell_all(held)
            return []

        if held is not None and held.qty > 0:
            if self.mode is None:
                self.mode = "core"
            if self.peak_close is None or close > self.peak_close:
                self.peak_close = close
            value = state.value(SYMBOL, held.qty)
            if self.mode == "scalp":
                sma = sum(self.closes[-SMA_BARS:]) // SMA_BARS \
                    if len(self.closes) >= SMA_BARS else None
                reverted = sma is not None and close >= sma
                took_profit = (
                    self.entry_price is not None
                    and close * BPS >= self.entry_price * (BPS + SCALP_TP_BPS)
                )
                stopped = (
                    self.entry_price is not None
                    and close * BPS <= self.entry_price * (BPS - SCALP_STOP_BPS)
                )
                timed_out = (
                    self.entry_bar is not None
                    and self.bars - self.entry_bar >= SCALP_MAX_BARS
                )
                if reverted or took_profit or stopped or timed_out \
                        or self._trend_down():
                    self.cooldown_until = self.bars + SCALP_COOLDOWN
                    return self._sell_all(held)
                return []
            # Core exits.
            trend_broken = (
                self.last_agg_close is not None
                and self.ema_slow is not None
                and self.last_agg_close * SCALE * BPS
                < self.ema_slow * (BPS - EXIT_BAND_BPS)
            ) or self._trend_down()
            trailed = (
                self.peak_close is not None
                and close * BPS < self.peak_close * (BPS - TRAIL_BPS)
            )
            stopped = value * BPS < held.cost * (BPS - HARD_STOP_BPS)
            if trend_broken or trailed or stopped:
                self.cooldown_until = self.bars + CORE_COOLDOWN
                return self._sell_all(held)
            return []

        # Flat: look for an entry.
        if self.bars <= self.cooldown_until:
            return []
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if self.agg_count >= MIN_AGG and self._trend_up(close) \
                and state.cash >= min_notional:
            self.pending_mode = "core"
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": state.cash,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        if len(self.closes) >= SMA_BARS and not self._trend_down():
            sma = sum(self.closes[-SMA_BARS:]) // SMA_BARS
            dipped = close * BPS <= sma * (BPS - DIP_BPS)
            turning = len(self.closes) >= 4 and close > self.closes[-4]
            size = state.cash * SCALP_FRAC_BPS // BPS
            if dipped and turning and size >= min_notional:
                self.pending_mode = "scalp"
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": size,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


_bot = RaceBot()
makefun_bars.run(_bot.on_batch)
