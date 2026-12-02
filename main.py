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

Order state is fill-aware. Every order is tracked as pending until
the next batch reports its fill, and the state an order implies
(tranches built, locks taken, the dip rebuy spent, an exit finished)
is applied only when the fill confirms it. A rejected buy therefore
does not consume its signal: a rejected first entry leaves the
crossing armed, and the bot retries the same crossing for up to 30
bars and 10 attempts while the entry filters still pass, with the
slippage cap widened after each max_slippage rejection. The buy cap
itself starts at 180 bps and rises with the pool impact the SDK
reports for the order size, so a thin pool does not reject tranches
on impact alone. Two re-entry guards sit on top of the peak-reclaim
guard: after a stale or hard-loss exit, a re-entry inside the guard
window needs a strong spread (22 bps) instead of the 12 bps band,
while the first entry of the race is unchanged; and after a
profitable time-cap exit, a continuation entry is allowed for 120
bars without a fresh crossing when the spread is still strong and
price has reclaimed the old peak.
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
BUY_CAP_MAX_BPS = 500
CAP_BOOST_STEP_BPS = 90
CAP_BOOST_MAX_BPS = 320
SELL_SLIPPAGE_CAP_BPS = 10000
MIN_ORDER_UNITS = 5_000_000  # 5 USDC in quote units (scale 6)

ENTRY_RETRY_BARS = 30
ENTRY_MAX_ATTEMPTS = 10
DIP_MAX_ATTEMPTS = 3
REENTRY_SPREAD_BPS = 22.0
CONT_BARS = 120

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
        self.dip_attempts = 0

        # Fill-aware order state: the one in-flight order and the
        # retry bookkeeping for a rejected entry crossing.
        self.pending = None
        self.entry_attempts = 0
        self.pending_entry_until = -1
        self.buy_cap_boost = 0
        self.last_exit_kind = None
        self.exit_kind = "other"
        self.cont_until = -1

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

    def _buy_cap(self, state, amount):
        """Slippage cap for a buy: the 180 bps base, raised to cover the
        pool impact of this size plus a gap allowance, plus a boost
        earned by earlier max_slippage rejections."""
        cap = BUY_SLIPPAGE_CAP_BPS
        impact = state.impact_bps(SYMBOL, amount)
        if impact is not None and 175 + impact > cap:
            cap = 175 + impact
        cap += self.buy_cap_boost
        return min(BUY_CAP_MAX_BPS, cap)

    def _buy_order(self, state, amount, kind, **payload):
        cid = state.client_id()
        self.pending = {"cid": cid, "side": "buy", "kind": kind,
                        "sent_seq": state.seq, **payload}
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": amount,
                "max_slippage_bps": self._buy_cap(state, amount)}

    def _sell_order(self, state, qty, frac, kind, **payload):
        sell_qty = int(qty * frac)
        if sell_qty <= 0:
            sell_qty = qty
        cid = state.client_id()
        self.pending = {"cid": cid, "side": "sell", "kind": kind,
                        "sent_seq": state.seq, **payload}
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL, "qty": sell_qty,
                "max_slippage_bps": SELL_SLIPPAGE_CAP_BPS}

    def _finish_exit(self, bar_index, cooldown, was_loss, kind, peak, gain_bps):
        self.cooldown_until = bar_index + cooldown
        self.guard_peak = peak
        self.guard_until = bar_index + GUARD_BARS
        self.tranche_attempts = 0
        self.tranches_done = 0
        self.lock1_done = False
        self.lock2_done = False
        self.exit_stage = 0
        self.last_exit_was_loss = was_loss
        self.last_exit_kind = kind
        self.dip_on = False
        self.dip_used = False
        self.dip_attempts = 0
        self.entry_attempts = 0
        self.pending_entry_until = -1
        self.buy_cap_boost = 0
        if kind == "timecap" and gain_bps > 0:
            self.cont_until = bar_index + CONT_BARS
        else:
            self.cont_until = -1

    def _resolve_pending(self, state, batch):
        """Apply the fill outcome of the in-flight order, if it arrived.

        Runs on every batch, including one whose bar is missing: the
        fills of the previous reply are delivered there. State that an
        order implies is set here, on its fill, never at send time, so
        a rejection leaves the signal that produced the order intact.
        """
        p = self.pending
        if p is None:
            return
        fill = None
        for f in batch.get("fills", []):
            if f.get("client_id") == p["cid"]:
                fill = f
                break
        if fill is None:
            if state.seq <= p["sent_seq"]:
                return
            # No fill record for an order sent on an earlier batch:
            # infer the outcome from the position change.
            holding = state.positions.get(SYMBOL)
            qty_now = holding.qty if holding else 0
            if p["side"] == "buy":
                filled = qty_now > p["prev_qty"]
            else:
                filled = qty_now < p["prev_qty"]
            reason = None if filled else "no_fill_record"
        else:
            filled = fill.get("status") == "filled"
            reason = fill.get("reason")
        self.pending = None
        kind = p["kind"]
        if filled:
            if p["side"] == "buy":
                self.buy_cap_boost = 0
            if kind == "entry":
                self.armed = False
                self.tranches_done = 1
                self.entry_attempts = 0
                self.pending_entry_until = -1
                self.cont_until = -1
            elif kind == "tranche":
                self.tranches_done += 1
            elif kind == "dip_buy":
                self.dip_used = True
                self.dip_on = True
                self.dip_entry_close = p["entry_close"]
                self.dip_peak_ref = p["peak_ref"]
            elif kind == "dip_sell":
                self.dip_on = False
            elif kind == "lock1":
                self.lock1_done = True
            elif kind == "lock2":
                self.lock2_done = True
            elif kind == "exit_stage1":
                self.exit_stage = 1
                self.exit_kind = p["exit_kind"]
            elif kind == "exit_full":
                self._finish_exit(p["bar_index"], p["cooldown"], p["was_loss"],
                                  p["exit_kind"], p["peak"], p["gain_bps"])
        else:
            if p["side"] == "buy" and reason == "max_slippage":
                self.buy_cap_boost = min(CAP_BOOST_MAX_BPS,
                                         self.buy_cap_boost + CAP_BOOST_STEP_BPS)
            if kind == "dip_buy" and self.dip_attempts >= DIP_MAX_ATTEMPTS:
                self.dip_used = True
            # Entry, tranche, lock and exit rejections need no rollback:
            # the state they would have set was never set, so the next
            # bar re-evaluates the same signal on its merits.

    def on_batch(self, state, batch):
        got_bar = self._update_history(batch)
        self._resolve_pending(state, batch)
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
                return [self._sell_order(state, qty, 1.0, "exit_full", prev_qty=qty,
                                         bar_index=bar_index, cooldown=COOLDOWN_BARS,
                                         was_loss=False, exit_kind="other",
                                         peak=self.peak_close, gain_bps=gain_bps)]

            if self.exit_stage == 1:
                return [self._sell_order(state, qty, 1.0, "exit_full", prev_qty=qty,
                                         bar_index=bar_index, cooldown=COOLDOWN_BARS,
                                         was_loss=False, exit_kind=self.exit_kind,
                                         peak=self.peak_close, gain_bps=gain_bps)]

            if gain_bps >= TIGHT2_AT_BPS:
                trail = TIGHT2_TRAIL_BPS
            elif gain_bps >= TIGHT_AT_BPS:
                trail = TIGHT_TRAIL_BPS
            else:
                trail = TRAIL_BPS
            if drawdown_bps >= trail:
                # Sell most now and the rest next bar: the second fill
                # trades against a fresh pool open at lower impact.
                self.tranche_attempts = MAX_TRANCHE_ATTEMPTS
                return [self._sell_order(state, qty, 0.65, "exit_stage1", prev_qty=qty,
                                         exit_kind="other")]
            if gain_bps <= -HARD_LOSS_BPS:
                return [self._sell_order(state, qty, 1.0, "exit_full", prev_qty=qty,
                                         bar_index=bar_index, cooldown=LOSS_COOLDOWN_BARS,
                                         was_loss=True, exit_kind="loss",
                                         peak=self.peak_close, gain_bps=gain_bps)]

            # Sell the dip add-on once the pullback has recovered.
            if self.dip_on:
                dip_gain_bps = (close / self.dip_entry_close - 1.0) * 10000.0 if self.dip_entry_close > 0 else 0.0
                recovered = close >= self.dip_peak_ref * (1.0 - DIP_RECOVER_BPS / 10000.0)
                if recovered or dip_gain_bps >= DIP_GAIN_BPS or spread < 0:
                    frac = min(0.5, DIP_FRAC * state.equity / pos_value) if pos_value > 0 else 1.0
                    return [self._sell_order(state, qty, frac, "dip_sell", prev_qty=qty)]
            if held_bars >= MAX_HOLD_BARS:
                return [self._sell_order(state, qty, 1.0, "exit_full", prev_qty=qty,
                                         bar_index=bar_index, cooldown=COOLDOWN_BARS,
                                         was_loss=False, exit_kind="timecap",
                                         peak=self.peak_close, gain_bps=gain_bps)]
            if held_bars >= STALE_BARS and gain_bps < STALE_GAIN_BPS:
                return [self._sell_order(state, qty, 1.0, "exit_full", prev_qty=qty,
                                         bar_index=bar_index, cooldown=COOLDOWN_BARS,
                                         was_loss=False, exit_kind="stale",
                                         peak=self.peak_close, gain_bps=gain_bps)]
            if spread < -BAND_BPS:
                self.tranche_attempts = MAX_TRANCHE_ATTEMPTS
                return [self._sell_order(state, qty, 0.6, "exit_stage1", prev_qty=qty,
                                         exit_kind="other")]

            if not self.lock1_done and gain_bps >= LOCK1_BPS:
                return [self._sell_order(state, qty, LOCK1_FRAC, "lock1", prev_qty=qty)]
            if not self.lock2_done and gain_bps >= LOCK2_BPS:
                return [self._sell_order(state, qty, LOCK2_FRAC, "lock2", prev_qty=qty)]

            # Rebuy a pullback once per trade, funded by the first lock.
            if (self.lock1_done and not self.dip_used and not self.dip_on
                    and self.dip_attempts < DIP_MAX_ATTEMPTS
                    and self.tranches_done >= TRANCHES and spread > 3.0
                    and drawdown_bps >= DIP_PULL_BPS
                    and close > self.closes[-2] and close > self.closes[-3]):
                amount = min(int(state.equity * DIP_FRAC), state.cash,
                             state.weight_room(SYMBOL))
                if amount >= MIN_ORDER_UNITS:
                    self.dip_attempts += 1
                    return [self._buy_order(state, amount, "dip_buy", prev_qty=qty,
                                            entry_close=float(close),
                                            peak_ref=self.peak_close)]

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
                return [self._buy_order(state, amount, "tranche", prev_qty=qty)]
            return []

        # Flat: look for a fresh trend entry.
        if spread < BAND_BPS:
            self.armed = True
            self.entry_attempts = 0
            self.pending_entry_until = -1
            self.buy_cap_boost = 0
        if bar_index < self.cooldown_until:
            return []
        if bars_left <= NO_ENTRY_LAST_BARS:
            return []
        # A crossing whose entry buys keep rejecting is given up after
        # the retry window or the attempt cap: disarm and wait for the
        # spread to fall below the band and cross again.
        if self.entry_attempts > 0 and (bar_index > self.pending_entry_until
                                        or self.entry_attempts >= ENTRY_MAX_ATTEMPTS):
            self.armed = False
            self.entry_attempts = 0
            self.pending_entry_until = -1
            self.buy_cap_boost = 0
            return []
        # Re-entry after a stale or hard-loss exit must clear a strong
        # spread inside the guard window; a continuation entry after a
        # profitable time-cap exit may skip the fresh-crossing wait on
        # the same strong-spread terms. The first entry keeps the band.
        required_spread = BAND_BPS
        if bar_index < self.guard_until and self.last_exit_kind in ("loss", "stale"):
            required_spread = REENTRY_SPREAD_BPS
        crossing = self.armed
        if not crossing and bar_index <= self.cont_until:
            crossing = True
            required_spread = max(required_spread, STRONG_SPREAD_BPS)
        if not crossing or spread <= required_spread:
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

        target_value = int(state.equity * TARGET_FRAC)
        amount = target_value // TRANCHES
        room = state.weight_room(SYMBOL)
        amount = min(amount, state.cash, room)
        if amount < MIN_ORDER_UNITS:
            return []
        self.lock1_done = False
        self.lock2_done = False
        self.dip_on = False
        self.dip_used = False
        self.dip_attempts = 0
        self.tranche_attempts = 1
        self.tranches_done = 0
        if self.entry_attempts == 0:
            self.pending_entry_until = bar_index + ENTRY_RETRY_BARS
        self.entry_attempts += 1
        return [self._buy_order(state, amount, "entry", prev_qty=0)]


bot = Bot()
makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)
