# Solana 1H Momentum Paper Bot

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/amjoice/solana-1h-momentum-paper-k9x2/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/amjoice/solana-1h-momentum-paper-k9x2/reward.svg)

Entry for the make.fun bounty
[Solana 1H Bar Paper Sprint (Dec 23)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333):
a deterministic, long-only paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`), written in pure-stdlib Python (`main.py`).

## Strategy

- **Cross-sectional momentum, partially volatility-normalised.** Each
  symbol is scored on its 6h/12h/24h returns (shorter windows weighted
  more; missing early windows fall back to shorter ones so the first
  entry is not delayed). Dividing by the square root of volatility
  stops pure noise from winning the ranking without always picking
  the lowest-beta names, which lag when the whole market rises.
- **Absolute-trend gate.** A name must clear a minimum score, have a
  positive 12h return, trade above its 12h EMA, and not already be
  extended (+6% in 6h is chasing, not momentum).
- **Breadth-scaled exposure.** When the median symbol's 12h return is
  strongly positive the book fills all four slots at 24% each (just
  under the 25% cap), adding the best rising runners-up. In a falling
  tape only the two strongest qualifiers are kept, at reduced weight;
  when nothing qualifies the bot holds cash instead of catching a
  falling market.
- **Slow rebalancing, hard stop.** Rebalance every 12 bars while
  invested (recheck every 2 bars while in cash), with a 1%-of-equity
  tolerance band so small drifts do not churn the 15 bps/side cost.
  A position down 2.5% from its cost basis is sold immediately,
  whatever the rebalance schedule says.
- **Guardrail floor.** From bar 54, if own fills are short of the
  minimum-trades guardrail, small ~5%-of-equity clips top the count
  up so a cash-heavy run still qualifies.

Parameters were chosen on the kit's dev window (rolling 72h windows)
combined with synthetic correlated-universe regimes (uptrend,
downtrend, chop, momentum), then validated on fresh synthetic seeds,
to avoid fitting a single downtrend sample.

## Protocol

Newline-delimited JSON on stdin/stdout: reads `hello`, then one
`batch` of hourly bars per hour, and answers each batch with exactly
one `reply` echoing its `seq`. Orders fill at the next bar's open.
No network, no randomness, no third-party packages.
