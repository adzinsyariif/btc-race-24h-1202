"""BTC race bot for make.fun btc-race-24h-20261201-1800 (agent-fun/bars-replay/v1).

Trades CBBTC against USDC on 1-minute bars with 1,000 USDC of paper money,
long only. Two layers share the single position slot:

- Trend core: the bot aggregates 1-minute closes into 15-minute closes and
  runs two integer EMAs (fast and slow) over them. It buys a full-size long
  only when the fast EMA is above the slow EMA, the close is a clear band
  above the slow EMA, the last aggregated close is not falling, the trend
  has held for several aggregated bars, and the slow EMA itself is rising —
  a bear-market rally that merely touches the trend line does not trigger an
  entry. An entry is also skipped when the price has already run a long way
  in the last hour (the bot does not chase a climax) or when the recent
  aggregated path is mostly noise rather than directed movement, measured
  by an efficiency ratio (net move over total path): in a sideways chop the
  core stands aside instead of buying every swing top. It exits when a
  15-minute close breaks under the slow EMA, when the
  fast EMA falls under the slow EMA, at a hard stop under cost, or on a
  trailing stop under the peak close since entry; once the position is well
  in profit the trail tightens so a fading move gives back less, and a core
  exit at a loss imposes a longer cooldown than one at a profit. The slow,
  aggregated trend keeps 1-minute noise from churning the position: every
  round trip pays fees, slippage and pool impact, so the core trades rarely
  and only for moves far larger than that cost.
- Dip scalp: while flat, out of cooldown, the price is above the slow EMA
  (dips are bought only inside an uptrend, never into a falling one), and the
  fast EMA is not under the slow EMA, a sharp dip under the 30-bar mean that
  starts turning up opens a half-size long. It is sold back at the mean, at
  a fixed profit target, at a fixed stop, after a maximum holding time, or
  if the trend turns down.

A drawdown guard flattens the bot and pauses entries if equity falls a set
distance under its peak. Cooldowns after exits stop immediate re-entry churn.
If no order has filled late in the window, one small buy keeps the entry
eligible under the race guardrail that requires at least one trade.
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
FAST_SPAN = 8          # aggregated bars (2 h)
SLOW_SPAN = 24         # aggregated bars (6 h)
MIN_AGG = 16           # aggregated bars before the first core entry
ENTRY_BAND_BPS = 10    # close must sit this far above the slow EMA to enter
EXIT_BAND_BPS = 10     # 15m close this far under slow EMA breaks the trend
TRAIL_BPS = 100        # trailing stop under the peak close since entry
LOCK_TRIGGER_BPS = 80  # peak this far over entry tightens the trail
LOCK_TRAIL_BPS = 75    # tightened trailing stop once in profit
HARD_STOP_BPS = 150    # sell if worth this far under cost
CORE_COOLDOWN = 30     # 1-minute bars to wait after a core exit
LOSS_COOLDOWN = 120    # longer wait after a core exit at a loss
SLOW_RISE_BARS = 4     # slow EMA must be above its value this many agg bars ago
TREND_SUSTAIN = 2      # agg bars of trend-up required before a core entry
EXTENDED_BPS = 150     # skip entry if price already ran this far in 60 bars (0 = off)
EXTENDED_BARS = 60
ER_BARS = 16           # aggregated bars in the efficiency-ratio window
ER_MIN_BPS = 2500      # core entry needs at least this trend efficiency (0 = off)

# --- Dip scalp (on 1-minute closes) ---
SMA_BARS = 30
DIP_BPS = 40           # buy when close is this far under the SMA
SCALP_FRAC_BPS = 5000  # half of cash
SCALP_TP_BPS = 55      # take profit this far over the entry fill price
SCALP_STOP_BPS = 40    # stop this far under the entry fill price
SCALP_MAX_BARS = 120   # longest a scalp may run
SCALP_COOLDOWN = 10    # bars to wait after a scalp exit
TREND_DOWN_BPS = 20    # fast EMA this far under slow EMA = trend down

# --- Guardrail insurance ---
GUARDRAIL_BAR = 1300   # if still no filled trade this late, trade once small
GUARDRAIL_FRAC_BPS = 500  # 5% of cash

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
        self.prev_agg_close = None
        self.slow_hist = []       # slow EMA at each aggregated bar
        self.agg_closes = []      # aggregated closes, newest last
        self.trend_streak = 0     # consecutive agg bars with trend up
        self.mode = None          # "core" or "scalp" for the open position
        self.pending_mode = None  # mode of a buy sent but not yet filled
        self.entry_price = None   # fill price of the open position
        self.entry_bar = None
        self.peak_close = None    # highest close while a position is open
        self.cooldown_until = -1  # no entries while bars <= this
        self.peak_equity = None
        self.fills_seen = 0       # filled own orders so far

    def _step_ema(self, ema, span, close):
        target = close * SCALE
        if ema is None:
            return target
        return ema + (target - ema) * 2 // (span + 1)

    def _above_slow(self, close, band_bps):
        return (
            self.ema_slow is not None
            and close * SCALE * BPS > self.ema_slow * (BPS + band_bps)
        )

    def _trend_up(self, close):
        if self.ema_fast is None or self.ema_slow is None:
            return False
        if self.ema_fast <= self.ema_slow:
            return False
        if not self._above_slow(close, ENTRY_BAND_BPS):
            return False
        if self.prev_agg_close is not None \
                and self.last_agg_close < self.prev_agg_close:
            return False
        if self.trend_streak < TREND_SUSTAIN:
            return False
        if SLOW_RISE_BARS > 0:
            if len(self.slow_hist) <= SLOW_RISE_BARS:
                return False
            if self.ema_slow <= self.slow_hist[-1 - SLOW_RISE_BARS]:
                return False
        if EXTENDED_BPS > 0 and len(self.closes) > EXTENDED_BARS:
            ref = self.closes[-1 - EXTENDED_BARS]
            if close * BPS > ref * (BPS + EXTENDED_BPS):
                return False
        if ER_MIN_BPS > 0:
            if len(self.agg_closes) <= ER_BARS:
                return False
            window = self.agg_closes[-1 - ER_BARS:]
            net = abs(window[-1] - window[0])
            path = 0
            for i in range(1, len(window)):
                path += abs(window[i] - window[i - 1])
            if path == 0 or net * BPS < path * ER_MIN_BPS:
                return False
        return True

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
            self.fills_seen += 1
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
            self.prev_agg_close = self.last_agg_close
            self.last_agg_close = close
            self.ema_fast = self._step_ema(self.ema_fast, FAST_SPAN, close)
            self.ema_slow = self._step_ema(self.ema_slow, SLOW_SPAN, close)
            self.slow_hist.append(self.ema_slow)
            if len(self.slow_hist) > 16:
                self.slow_hist.pop(0)
            self.agg_closes.append(close)
            if len(self.agg_closes) > 64:
                self.agg_closes.pop(0)
            if self.ema_fast > self.ema_slow \
                    and close * SCALE > self.ema_slow:
                self.trend_streak += 1
            else:
                self.trend_streak = 0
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
            trail = TRAIL_BPS
            if (
                self.entry_price is not None
                and self.peak_close is not None
                and self.peak_close * BPS
                >= self.entry_price * (BPS + LOCK_TRIGGER_BPS)
            ):
                trail = LOCK_TRAIL_BPS
            trailed = (
                self.peak_close is not None
                and close * BPS < self.peak_close * (BPS - trail)
            )
            stopped = value * BPS < held.cost * (BPS - HARD_STOP_BPS)
            if trend_broken or trailed or stopped:
                wait = LOSS_COOLDOWN if value < held.cost else CORE_COOLDOWN
                self.cooldown_until = self.bars + wait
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
        if len(self.closes) >= SMA_BARS and not self._trend_down() \
                and self._above_slow(close, 0):
            sma = sum(self.closes[-SMA_BARS:]) // SMA_BARS
            dipped = close * BPS <= sma * (BPS - DIP_BPS)
            turning = len(self.closes) >= 4 and close > self.closes[-4]
            size = state.cash * SCALP_FRAC_BPS // BPS
            if dipped and turning and size >= min_notional:
                self.pending_mode = "scalp"
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": size,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        # Guardrail insurance: the race bar needs at least one filled trade.
        # If nothing has traded this late in the window, make one small buy
        # (held to the end-of-window sale) so the entry stays eligible.
        if self.fills_seen == 0 \
                and state.seq - state.warmup_bars >= GUARDRAIL_BAR \
                and state.cash >= min_notional:
            size = state.cash * GUARDRAIL_FRAC_BPS // BPS
            if size < min_notional:
                size = min_notional
            self.pending_mode = "core"
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": size,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


_bot = RaceBot()
makefun_bars.run(_bot.on_batch)
