"""BTC 24h race bot: slow trend capture with staged entries and guarded exits.

Strategy in one paragraph: follow the slow trend of cbBTC with a 30/120
minute EMA pair. Enter long only on a fresh spread crossing above an
11 bps hysteresis band while price sits above the slow EMA, the fast EMA
is rising, and the last hour actually moved (60-minute range at least
35 bps, unless the spread itself is already strong). The position is
built in nine tranches on consecutive bars, which spreads the buy over
nine separate pool opens and cuts the constant-product impact of a
single full-size order to about a basis point per tranche. While
long, two profit locks trim 15% at +170 bps and another 20% at
+320 bps against cost. Cash freed by the first lock can be put back
to work once: if price later pulls back at least 45 bps from its peak
while the trend still holds and turns back up, the bot rebuys up to
12% of equity and sells that add-on when price recovers to near the
peak or the add-on is up 50 bps. The exit is the first of: a trailing stop 150 bps under the
peak close (tightened to 90 bps once the trade is up 180 bps and to
70 bps once it is up 320 bps), a hard loss stop at -90 bps, a
stale-trade exit after 260 bars without progress, a 960-bar time cap,
or the EMA spread closing below -12 bps (sold in two stages). After
any exit a 25-bar cooldown applies (60 after a hard loss, and the
next entry after a hard loss also needs the slow EMA rising), and for
260 bars a re-entry must first reclaim the previous trade's peak
close, which keeps the bot out of lower-high chop after a trend ends.

Costs shape every threshold: a full-size round trip pays roughly
26-33 bps in fees, modelled slippage and impact, so the bot only
trades slow moves that can clear that hurdle and otherwise holds cash.
Everything is deterministic: decisions use bar data and account state
only, never the clock or unseeded randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

FAST_SPAN = 30
SLOW_SPAN = 120
BAND_BPS = 12.0
STRONG_SPREAD_BPS = 22.0
RANGE_MIN_BPS = 35.0
RANGE_WINDOW = 60

TARGET_FRAC = 0.94
TRANCHES = 9
MAX_TRANCHE_ATTEMPTS = 18

TRAIL_BPS = 150.0
TIGHT_TRAIL_BPS = 90.0
TIGHT_AT_BPS = 180.0
TIGHT2_TRAIL_BPS = 70.0
TIGHT2_AT_BPS = 320.0
HARD_LOSS_BPS = 90.0
STALE_BARS = 260
STALE_GAIN_BPS = 15.0
MAX_HOLD_BARS = 960

LOCK1_BPS = 170.0
LOCK1_FRAC = 0.15
LOCK2_BPS = 320.0
LOCK2_FRAC = 0.20

DIP_PULL_BPS = 45.0
DIP_FRAC = 0.12
DIP_GAIN_BPS = 50.0
DIP_RECOVER_BPS = 10.0

COOLDOWN_BARS = 25
LOSS_COOLDOWN_BARS = 60
GUARD_BARS = 260
GUARD_BPS = 8.0

BUY_SLIPPAGE_CAP_BPS = 180
SELL_SLIPPAGE_CAP_BPS = 10000
MIN_ORDER_UNITS = 5_000_000  # 5 USDC in quote units (scale 6)

TOTAL_BARS = 1440
NO_ENTRY_LAST_BARS = 25
FORCE_EXIT_LAST_BARS = 3


class Bot:
    def __init__(self):
        self.closes = []
        self.highs = []
        self.lows = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_fast_hist = []
        self.bars_seen = 0
        self.warmup_bars = 0

        self.had_position = False
        self.entry_bar = None
        self.peak_close = 0.0
        self.tranche_attempts = 0
        self.tranches_done = 0
        self.lock1_done = False
        self.lock2_done = False
        self.exit_stage = 0
        self.cooldown_until = -1
        self.guard_peak = 0.0
        self.guard_until = -1
        self.armed = True
        self.last_exit_was_loss = False
        self.ema_slow_hist = []
        self.dip_on = False
        self.dip_entry_close = 0.0
        self.dip_peak_ref = 0.0
        self.dip_used = False

    def on_hello(self, state):
        self.warmup_bars = state.warmup_bars

    def _update_history(self, batch):
        """Append this batch's CBBTC bar, if present. Returns True if a bar arrived."""
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is None:
            return False
        close = int(bar["c"])
        self.closes.append(close)
        self.highs.append(int(bar["h"]))
        self.lows.append(int(bar["l"]))
        self.bars_seen += 1
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            af = 2.0 / (FAST_SPAN + 1)
            asl = 2.0 / (SLOW_SPAN + 1)
            self.ema_fast = af * close + (1.0 - af) * self.ema_fast
            self.ema_slow = asl * close + (1.0 - asl) * self.ema_slow
        self.ema_fast_hist.append(self.ema_fast)
        self.ema_slow_hist.append(self.ema_slow)
        return True

    def _spread_bps(self):
        return (self.ema_fast / self.ema_slow - 1.0) * 10000.0

    def _range_bps(self):
        if len(self.highs) < RANGE_WINDOW:
            return 9999.0
        hi = max(self.highs[-RANGE_WINDOW:])
        lo = min(self.lows[-RANGE_WINDOW:])
        if lo <= 0:
            return 9999.0
        return (hi / lo - 1.0) * 10000.0

    def _sell(self, qty, frac):
        sell_qty = int(qty * frac)
        if sell_qty <= 0:
            sell_qty = qty
        return {"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                "max_slippage_bps": SELL_SLIPPAGE_CAP_BPS}

    def _finish_exit(self, bar_index, cooldown, was_loss=False):
        self.cooldown_until = bar_index + cooldown
        self.guard_peak = self.peak_close
        self.guard_until = bar_index + GUARD_BARS
        self.tranche_attempts = 0
        self.tranches_done = 0
        self.lock1_done = False
        self.lock2_done = False
        self.exit_stage = 0
        self.last_exit_was_loss = was_loss
        self.dip_on = False
        self.dip_used = False

    def on_batch(self, state, batch):
        got_bar = self._update_history(batch)
        if state.warming_up:
            return []
        if not got_bar or self.bars_seen < SLOW_SPAN + 5:
            return []

        bar_index = self.bars_seen
        close = self.closes[-1]
        spread = self._spread_bps()
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        cost = holding.cost if holding else 0

        if qty > 0 and not self.had_position:
            self.had_position = True
            self.entry_bar = bar_index
            self.peak_close = float(close)
        if qty == 0 and self.had_position:
            self.had_position = False
            self.entry_bar = None

        scored_bars = self.bars_seen - self.warmup_bars
        bars_left = TOTAL_BARS - scored_bars

        if qty > 0:
            if close > self.peak_close:
                self.peak_close = float(close)
            pos_value = state.value(SYMBOL, qty)
            gain_bps = (pos_value / cost - 1.0) * 10000.0 if cost > 0 else 0.0
            drawdown_bps = (self.peak_close / close - 1.0) * 10000.0 if close > 0 else 0.0
            held_bars = bar_index - self.entry_bar if self.entry_bar is not None else 0

            if bars_left <= FORCE_EXIT_LAST_BARS:
                self._finish_exit(bar_index, COOLDOWN_BARS)
                return [self._sell(qty, 1.0)]

            if self.exit_stage == 1:
                self._finish_exit(bar_index, COOLDOWN_BARS)
                return [self._sell(qty, 1.0)]

            if gain_bps >= TIGHT2_AT_BPS:
                trail = TIGHT2_TRAIL_BPS
            elif gain_bps >= TIGHT_AT_BPS:
                trail = TIGHT_TRAIL_BPS
            else:
                trail = TRAIL_BPS
            if drawdown_bps >= trail:
                # Sell most now and the rest next bar: the second fill
                # trades against a fresh pool open at lower impact.
                self.exit_stage = 1
                self.tranche_attempts = MAX_TRANCHE_ATTEMPTS
                return [self._sell(qty, 0.65)]
            if gain_bps <= -HARD_LOSS_BPS:
                self._finish_exit(bar_index, LOSS_COOLDOWN_BARS, was_loss=True)
                return [self._sell(qty, 1.0)]

            # Sell the dip add-on once the pullback has recovered.
            if self.dip_on:
                dip_gain_bps = (close / self.dip_entry_close - 1.0) * 10000.0 if self.dip_entry_close > 0 else 0.0
                recovered = close >= self.dip_peak_ref * (1.0 - DIP_RECOVER_BPS / 10000.0)
                if recovered or dip_gain_bps >= DIP_GAIN_BPS or spread < 0:
                    self.dip_on = False
                    frac = min(0.5, DIP_FRAC * state.equity / pos_value) if pos_value > 0 else 1.0
                    return [self._sell(qty, frac)]
            if held_bars >= MAX_HOLD_BARS:
                self._finish_exit(bar_index, COOLDOWN_BARS)
                return [self._sell(qty, 1.0)]
            if held_bars >= STALE_BARS and gain_bps < STALE_GAIN_BPS:
                self._finish_exit(bar_index, COOLDOWN_BARS)
                return [self._sell(qty, 1.0)]
            if spread < -BAND_BPS:
                self.exit_stage = 1
                self.tranche_attempts = MAX_TRANCHE_ATTEMPTS
                return [self._sell(qty, 0.6)]

            if not self.lock1_done and gain_bps >= LOCK1_BPS:
                self.lock1_done = True
                return [self._sell(qty, LOCK1_FRAC)]
            if not self.lock2_done and gain_bps >= LOCK2_BPS:
                self.lock2_done = True
                return [self._sell(qty, LOCK2_FRAC)]

            # Rebuy a pullback once per trade, funded by the first lock.
            if (self.lock1_done and not self.dip_used and not self.dip_on
                    and self.tranches_done >= TRANCHES and spread > 3.0
                    and drawdown_bps >= DIP_PULL_BPS
                    and close > self.closes[-2] and close > self.closes[-3]):
                amount = min(int(state.equity * DIP_FRAC), state.cash,
                             state.weight_room(SYMBOL))
                if amount >= MIN_ORDER_UNITS:
                    self.dip_used = True
                    self.dip_on = True
                    self.dip_entry_close = float(close)
                    self.dip_peak_ref = self.peak_close
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": amount,
                             "max_slippage_bps": BUY_SLIPPAGE_CAP_BPS}]

            # Continue building the position in tranches while the trend holds.
            if self.tranches_done < TRANCHES and self.tranche_attempts < MAX_TRANCHE_ATTEMPTS:
                if spread <= 0:
                    self.tranches_done = TRANCHES
                    return []
                target_value = int(state.equity * TARGET_FRAC)
                need = target_value - pos_value
                remaining = TRANCHES - self.tranches_done
                if need < MIN_ORDER_UNITS:
                    self.tranches_done = TRANCHES
                    return []
                amount = need // remaining
                room = state.weight_room(SYMBOL)
                amount = min(amount, state.cash, room)
                if amount < MIN_ORDER_UNITS:
                    return []
                self.tranche_attempts += 1
                self.tranches_done += 1
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": amount,
                         "max_slippage_bps": BUY_SLIPPAGE_CAP_BPS}]
            return []

        # Flat: look for a fresh trend entry.
        if spread < BAND_BPS:
            self.armed = True
        if bar_index < self.cooldown_until:
            return []
        if bars_left <= NO_ENTRY_LAST_BARS:
            return []
        if not self.armed or spread <= BAND_BPS:
            return []
        if close <= self.ema_slow:
            return []
        if len(self.ema_fast_hist) < 6 or self.ema_fast_hist[-1] <= self.ema_fast_hist[-6]:
            return []
        if self.last_exit_was_loss:
            if len(self.ema_slow_hist) < 21 or self.ema_slow_hist[-1] <= self.ema_slow_hist[-21]:
                return []
        if bar_index < self.guard_until and self.guard_peak > 0:
            if close < self.guard_peak * (1.0 - GUARD_BPS / 10000.0):
                return []
        if self._range_bps() < RANGE_MIN_BPS and spread < STRONG_SPREAD_BPS:
            return []

        self.armed = False
        self.lock1_done = False
        self.lock2_done = False
        self.dip_on = False
        self.dip_used = False
        self.tranche_attempts = 1
        self.tranches_done = 1
        target_value = int(state.equity * TARGET_FRAC)
        amount = target_value // TRANCHES
        room = state.weight_room(SYMBOL)
        amount = min(amount, state.cash, room)
        if amount < MIN_ORDER_UNITS:
            return []
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": amount,
                 "max_slippage_bps": BUY_SLIPPAGE_CAP_BPS}]


bot = Bot()
makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)
