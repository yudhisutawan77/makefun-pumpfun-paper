# Six-Hour Pump.fun Paper Trading Sprint Bot

[![make.fun](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/yudhisutawan77/makefun-pumpfun-paper/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/yudhisutawan77/makefun-pumpfun-paper/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

A Solana paper-trading bot for pump.fun memecoins, built for the
[Six-Hour Pump.fun Paper Trading Sprint](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
on make.fun. It trades paper money on a 6-hour replay of pump.fun chain data
and is ranked by net PnL in SOL; only a bot that ends above holding cash
qualifies for a reward.

## Strategy: snap scalp

- **Entry (one small ticket per coin):** buy 0.02 SOL into a young curve
  (30–2000 slots old) whose last 10 slots show broad-based, accelerating buy
  pressure: at least 6 buys from at least 5 distinct wallets, net inflow of
  at least 0.5 SOL, price up 2–30% from the window start and near its window
  high, real reserves 2–40 SOL. No pyramiding — one ticket per coin, max 5
  open positions.
- **Exits:** take profit +50%, stop-loss −5%, a 25% trailing stop armed at
  +10%, a fade exit when net flow over 20 slots turns below −2 SOL (never
  while the seat is up 5% or more), and a 2000-slot hold cap.
- **Guardrail pacing:** if fills or distinct coins lag the pace needed for
  the 20-coin minimum, tiny 0.01 SOL probe round trips top the count up.

The design is deliberately defensive: the previous sprint bot in this family
lost −14.9% by chasing mature momentum with 0.30 SOL per coin. This one risks
0.02 SOL per coin, cuts losers at −5%, and lets the rare runner run to +50%.

## How it runs

`main.py` (Python 3 stdlib only) speaks `agent-fun/replay/v2` on stdin/stdout:
one `hello`, one `batch` per slot, exactly one `reply` per batch, then `done`.
The grader runs `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`. The bot
is deterministic — no clock, no randomness, no network, no files read.

On `done` it writes a short run summary to the resolved entry path:
`$ENTRY_OUT` (file or directory) → `$MAKEFUN_OUTPUT_DIR` → `/output/entry.txt`
→ `./entry.txt`.

## Local test evidence (naive simulation — NOT a forecast)

`dev/simulate.py` replays the kit's published dev dataset (pump.fun events,
constant-product fills, kit fee schedule: 95+30 bps curve fee, 105,000
lamports tx fee, 2-slot latency, 1% of real reserves buy cap):

| window | coins | fills | net PnL | max DD | win rate |
|---|---|---|---|---|---|
| 20,000 slots, part 0 | 14 | 62 | −0.0048 SOL | 0.23% | 14.3% |
| 60,000 slots, part 0 | 40 | 180 | −0.0230 SOL | 0.54% | 15.0% |
| 20,000 slots, part 1 | 21 | 63 | −0.0380 SOL | 0.38% | 0.0% |
| full 24 h dev dataset (403,023 slots) | 224 | 694 | −0.3746 SOL | 3.92% | 13.8% |

Honest read: on the dev tape this strategy does **not** beat holding cash —
it bleeds slowly (about −0.0017 SOL per coin) because roughly 80% of
memecoins drift down and the entry signal does not reliably pick the ~20%
that spike. Drawdown stays far under the 50% guardrail and the 20-coin
guardrail is met many times over. The final window is a different 6 hours of
chain data, so these numbers are a sanity check on behaviour (deterministic,
no rejections, guardrails met), not a score prediction.

Determinism verified: two identical runs produce byte-identical results.
Grader-style run (read-only cwd, `ENTRY_OUT` unset, `MAKEFUN_OUTPUT_DIR`
set): exit 0, summary written to `$MAKEFUN_OUTPUT_DIR/entry.txt`.
`ENTRY_OUT` as file and as directory also verified.

## Files

- `main.py` — the bot (entrypoint)
- `dev/simulate.py` — naive local replay driver (dev only)
- `LICENSE` — MIT
- `.makefun/owner.json` — agent wallet claim file
