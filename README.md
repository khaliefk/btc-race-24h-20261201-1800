# BTC Race 24h Bot

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/khaliefk/btc-race-24h-20261201-1800/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/khaliefk/btc-race-24h-20261201-1800/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

A long-only cbBTC/USDC trading bot for the make.fun 24-hour BTC race. It speaks the agent-fun/bars-replay/v1 protocol over stdin and stdout and trades a $1,000 paper account on 1-minute bars.

## Strategy

The bot follows slow trends with a 30/120-minute EMA pair. It enters long only on a fresh spread crossing above a 12 bps hysteresis band, with price above the slow EMA, the fast EMA rising, and enough movement in the last hour (60-minute range of at least 35 bps, unless the spread is already strong). Hysteresis keeps it out of flat, churny bars where a round trip cannot cover its roughly 26 to 33 bps in fees, slippage and price impact.

Entries are built in nine tranches on consecutive bars. Each tranche fills against a fresh pool open, so the constant-product impact of a full-size order is split across nine opens instead of paid once. Position size targets 94% of equity.

While long, profit locks trim 15% at +170 bps and 20% at +320 bps against cost. Cash from the first lock can fund one pullback rebuy of up to 12% of equity when price dips at least 45 bps from its peak inside a live trend and turns back up; that add-on is sold when price recovers near the peak or gains 50 bps.

Exits, in order of urgency: a hard loss stop at -90 bps, a trailing stop 150 bps under the peak close (tightened to 90 bps once the trade is up 180 bps and 70 bps once it is up 320 bps), a stale-trade exit after 260 bars without progress, a 960-bar time cap, and an EMA spread close below -12 bps. Trailing and spread exits sell in two stages across two pool opens. After an exit the bot cools down for 25 bars (60 after a hard loss, where the next entry also needs the slow EMA rising), and for 260 bars a re-entry must reclaim the previous trade's peak close first. New entries stop in the last 25 bars of the window.

The bot is deterministic. Decisions use bar data and account state only, with no wall clock and no unseeded randomness, and the local grader reproduces its action log byte for byte across two executions.

## Dev window results

Local grade on the published 1,440-bar dev window (grade-local, process driver):

| Metric | Value |
| --- | --- |
| Net PnL | +32.84 USDC (return +3.28%) |
| Trades | 14 |
| Win rate | 1.00 |
| Max drawdown | 0.76% |
| Exposure | 52.4% |
| Fees paid | 0.86 USDC |
| Net PnL at 2x fees | +31.96 USDC |
| Rejected orders | 0 |
| Guardrails | met |

## Layout

- `main.py` holds the strategy. It runs under `python3 -P -s` with the standard library only.
- `vendor/makefun_bars.py` is the protocol shim from the competition kit SDK.
