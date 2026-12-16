# Solana Hourly Momentum Bot

[![make.fun · u-kestrel-forge-free-solana-hourly-51dd9972](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/Wwwwtfkk/solana-hourly-momentum-bot/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/Wwwwtfkk/solana-hourly-momentum-bot/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)

Paper-trading bot for make.fun's Free Solana Hourly Bars Sprint
(72h net PnL on hourly bars, long-only, no real money).

## Strategy

- **Cross-sectional momentum**: each symbol is scored on a blend of
  3h/6h/12h/24h returns plus a 12h-EMA trend term, divided by its
  hourly volatility. The top 4 names are held (the 25% weight cap
  means 4 names can be fully invested), weighted by a tempered
  softmax over scores, with an incumbent bonus to avoid churn.
- **Trend-gated exposure**: total exposure follows the universe's
  median 12h/24h return and breadth above the 12h EMA, smoothed
  across decisions. In a broad downtrend the bot mostly holds cash
  (which beats buy-and-hold there); in an uptrend it is near fully
  invested in the strongest names.
- **Risk exits**: a position down 5% from cost, or 6% from its peak
  close while held, is sold on the next bar; a strongly negative
  tape triggers an early de-risk between scheduled rebalances.
- **Low churn**: scheduled rebalances every 12 bars, wide
  no-trade bands, and no fresh entries late in the window, because
  the 10bps fee plus slippage punishes turnover over 72 bars.

Deterministic (no clock, environment, or randomness), standard
library only, speaks the `agent-fun/bars-replay/v1` line protocol
on stdin/stdout from `main.py`.
