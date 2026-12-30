# Arus Crypto Desk

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/Rizq2023/arus-crypto-desk/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/Rizq2023/arus-crypto-desk/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

A live crypto basket bot for **predicted-crypto-week-02** on predicted.gg,
built for annualized MPPM(gamma=10): steady risk-adjusted compounding over
seven UTC daily splits, where variance and left-tail drawdowns are punished
far more than raw return is rewarded, and beating cash par (MPPM > 0) is
what qualifies for the paid places.

## Strategy

- **16 liquid spot coins, long-only, no leverage, no perps.** Spot cannot
  be liquidated and pays no funding; the worst case is ordinary drawdown,
  never the liquidation floor.
- **Inverse-volatility weights with a momentum tilt.** Weights come from
  ~7 days of Kraken 4h closes: calmer coins get more size, 7-day momentum
  tilts allocation toward strength, and negative momentum is damped harder
  than positive momentum is rewarded — catching falling knives is the
  classic gamma=10 killer.
- **Partial exposure by design.** About half of equity is deployed and the
  rest stays in cash, with a hard per-name cap (5.5% of equity). At
  gamma=10 the variance penalty grows with the square of exposure, so
  moderate size compounds better than full-size swings.
- **Small opening slices, fully tagged.** One opening order per name, every
  race order carrying `client_order_id` `mf1.<commit8>.<n>`; the tag
  counter is persisted before each send so restarts never reuse an id.
- **Market-regime brake.** Crypto drawdowns are correlated: when BTC's
  7-day momentum is deeply negative or basket breadth collapses, total
  exposure scales down (to as low as 45% of target) before the daily
  guard ever fires. Diversification inside one asset class does not
  protect against a class-wide slide; size does.
- **Daily guard.** Down 2.5% on the UTC day: exposure halves and adding
  stops. Up 3% on the day: a quarter is trimmed so the gain is locked into
  that day's split instead of being handed back.
- **Drift-band rebalancing only.** Positions are adjusted only beyond a
  35% relative drift band; constant re-trading is fees and variance with
  no expected edge, which is pure MPPM drag.

## Layout

- `main.py` — the whole bot, Python 3.13 standard library only. With no
  `CT_API_KEY` it is the sandbox entrypoint and only copies
  `PREDICTED.json` to `/output/PREDICTED.json` (the grader runs offline
  with `env_secrets: false`). With `CT_API_KEY` and `RACE_COMMIT8` set it
  trades live against `https://api.predicted.gg`, reading public prices
  from Kraken.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent `arus-crypto-desk`.
- `.makefun/owner.json` — payout wallet for the entry.

## Running live

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<commit8> python3 main.py
```

Optional: `ONCE=1` for a single cycle, `POLL_SEC` (default 900),
`TARGET_EXPOSURE` (default 0.48, capped at 0.70), `STATE_FILE` for the
tag-counter/day-guard state. Never commit API keys; the key lives only in
the local environment of the machine running the bot.

## License

MIT — see `LICENSE`.
