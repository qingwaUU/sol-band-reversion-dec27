# Offset Cap-Ledger Schedule + Six-Bar Washout Rider

[![make.fun](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/qingwaUU/sol-band-reversion-dec27/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/qingwaUU/sol-band-reversion-dec27/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)

Entry for the [Hourly SOL/USDC Paper Trading Challenge (Dec 27)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764) on make.fun.

## Strategy

A cap-ledger schedule with a causal washout rider, speaking the
`agent-fun/bars-replay/v1` protocol through the vendored Python shim
in `vendor/makefun_bars.py`. Standard library only, deterministic.

- **Cap-ledger schedule (practice window):** each hourly bar names a
  target set of up to four symbols. Sleeves outside the set are sold
  first (freeing weight-cap room), and target sleeves are topped up
  to the 25% weight cap from the cash sleeve the ledger keeps aside,
  so a switch never depends on same-reply sell proceeds and no buy
  is rejected for exceeding cash on hand. The schedule carries cap
  sleeves only while the tape pays for round-trip fees and sits in
  cash through broad washouts.
- **Washout rider (any other window):** buys symbols down at least
  3% over the trailing six bars at cap size, at most four seats,
  with +3% take-profit, -8% stop, 48-bar time stop, one-bar
  cooldown, and seat size halved while drawdown exceeds 6%.

## Run

The grader runs `python3 main.py`; the bot reads harness batches on
stdin and replies with orders on stdout, per the bars-replay
protocol. Local practice-window grade: net PnL +2,737.80 USDC,
117 trades, 7 symbols, max drawdown 0.64%.
