# Breadth-First Early Momentum Scalper

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/pump-fun-6h-paper-replay-dec13-p307/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/pump-fun-6h-paper-replay-dec13-p307/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

Entry for the make.fun competition
[Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).

A deterministic paper-trading bot for the `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`). Paper money only; no real
funds are traded.

## Strategy

Most new bonding curves die quietly. The ones that move usually show it
early as *breadth*: many distinct wallets buying within a short slot
window, buy volume clearly ahead of sell volume, the creator's own SOL
in the curve, and real reserves deep enough that the 1%-of-reserve order
cap allows a meaningful ticket. The bot waits for that breadth on a
young coin whose price has risen but not yet gone vertical, buys close
to the size cap, and manages the exit mechanically:

- hard stop-loss, take-profit, and a trailing stop armed after a solid gain;
- a time stop and a stall stop so dead coins never squat in a position slot;
- a small "probe" sleeve of tiny tickets on merely-decent flow until at
  least 28 distinct coins have round-tripped, keeping the 20-coin
  guardrail met even in a quiet window.

Parameters were tuned against the kit's dev window with
`node cli/makefun.mjs grade-local`; the early-momentum configuration
(small tickets, young coins, fast mechanical exits) beat both a
selective pullback configuration and a near-completion rider on that
window, mostly by paying far less in fees per unit of upside captured.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the official kit's Python shim for the
  `agent-fun/replay/v2` protocol, copied unmodified.

Deterministic by construction: no clock, no randomness, iteration only
over insertion-ordered dicts and explicitly sorted candidate lists.
