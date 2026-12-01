"""Naive local replay driver for the pump.fun sprint bot (dev only, not shipped
as part of the graded entry logic).

Reads the kit's published dev dataset (NDJSON.gz pump.fun events), groups them
into per-slot batches, and pipes them to main.py over stdin/stdout exactly as
the agent-fun/replay/v2 harness does: one hello, one batch per slot, one reply
per batch, then done. Orders execute 2 slots later (latency_slots) against the
reserves of that slot with a constant-product fill, the kit fee schedule
(95 + 30 bps curve fee, 5,000 + 100,000 lamports tx fee), the 1% of real
reserves buy cap, and 5 max open positions. This is a naive simulation, not
the real grader: it ignores intra-slot trade interleaving, slippage rejections
and counterparty effects, so its numbers are a sanity check, not a forecast.

Usage:
    python3 dev/simulate.py [--slots N] [--parts 0,1] [--out-dir DIR]
"""

import argparse
import gzip
import json
import math
import os
import subprocess
import sys

LAMPORTS = 1_000_000_000
START_SOL = 10.0
TX_FEE = 105_000            # base 5,000 + priority 100,000 lamports
CURVE_FEE_BPS = 125         # 95 protocol + 30 creator
LATENCY_SLOTS = 2
MAX_OPEN = 5
MAX_ORDER_BPS = 100         # 1% of real reserves per mint per batch
MAX_ORDERS_BATCH = 16
DATASET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "..", "makefun-pumpfun-bot", "kit",
                           "u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed-kit",
                           "dataset", "events")

HELLO = {
    "type": "hello",
    "protocol": "agent-fun/replay/v2",
    "seed": "0",
    "capital": {"lamports": str(int(START_SOL * LAMPORTS))},
    "caps": {
        "max_open_positions": MAX_OPEN,
        "max_order_bps_of_real_reserve": MAX_ORDER_BPS,
        "max_orders_per_batch": MAX_ORDERS_BATCH,
        "shorts": False,
        "leverage": False,
    },
    "fees": {
        "protocol_bps_fallback": 95,
        "creator_bps_fallback": 30,
        "base_fee_lamports": "5000",
        "priority_fee_lamports": "100000",
        "failed_tx_bps": 200,
    },
    "latency_slots": LATENCY_SLOTS,
}


def load_events(parts, max_slots):
    """Yield (slot, event-dict) in file order, stopping after max_slots of span."""
    events = []
    first_slot = None
    for part in parts:
        path = os.path.join(DATASET_DIR, "part-%05d.ndjson.gz" % part)
        with gzip.open(path, "rt") as fh:
            for line in fh:
                ev = json.loads(line)
                slot = ev["slot"]
                if first_slot is None:
                    first_slot = slot
                if max_slots and slot - first_slot >= max_slots:
                    return events
                events.append((slot, ev))
    return events


def curve_snapshot(ev):
    """Reserves after an event, as (vtok, vquo, rtok, rquo)."""
    if ev["event"] == "CreateEvent":
        return (int(ev["virtual_token_reserves"]), int(ev["virtual_sol_reserves"]),
                int(ev["real_token_reserves"]), 0)
    if ev["event"] == "TradeEvent":
        return (int(ev["virtual_token_reserves"]), int(ev["virtual_sol_reserves"]),
                int(ev["real_token_reserves"]), int(ev["real_sol_reserves"]))
    return None


class Market:
    """Naive constant-product execution against the event tape."""

    def __init__(self):
        self.reserves = {}      # mint -> [vtok, vquo, rtok, rquo]
        self.complete = set()
        self.cash = int(START_SOL * LAMPORTS)
        self.seats = {}         # mint -> [tokens, cost_lamports]
        self.fills = []         # (client_id, mint, status, reason)
        self.pending = []       # (exec_slot, ticket)
        self.rejected = 0
        self.realized = {}      # mint -> realized PnL lamports
        self.round_trips = set()

    def apply_event(self, ev):
        mint = ev["mint"]
        if ev["event"] == "CompleteEvent":
            self.complete.add(mint)
            return
        snap = curve_snapshot(ev)
        if snap is not None:
            self.reserves[mint] = list(snap)

    def queue(self, exec_slot, ticket):
        self.pending.append((exec_slot, ticket))

    def execute_due(self, slot):
        due = [t for t in self.pending if t[0] <= slot]
        self.pending = [t for t in self.pending if t[0] > slot]
        out = []
        for _exec_slot, ticket in due:
            out.append(self._execute(ticket))
        return out

    def _execute(self, ticket):
        mint = ticket["mint"]
        cid = ticket["client_id"]
        side = ticket["side"]
        if mint in self.complete:
            self.rejected += 1
            return {"client_id": cid, "mint": mint, "status": "rejected",
                    "reason": "token_complete"}
        curve = self.reserves.get(mint)
        if curve is None:
            self.rejected += 1
            return {"client_id": cid, "mint": mint, "status": "rejected",
                    "reason": "not_in_universe"}
        vtok, vquo, rtok, rquo = curve
        if side == "buy":
            quote = int(ticket["quote_lamports"])
            if quote <= 0:
                self.rejected += 1
                return {"client_id": cid, "mint": mint, "status": "rejected",
                        "reason": "zero_amount"}
            if quote > rquo * MAX_ORDER_BPS // 10_000:
                self.rejected += 1
                return {"client_id": cid, "mint": mint, "status": "rejected",
                        "reason": "max_order_size"}
            if quote + TX_FEE > self.cash:
                self.rejected += 1
                return {"client_id": cid, "mint": mint, "status": "rejected",
                        "reason": "insufficient_cash"}
            if mint not in self.seats and len(self.seats) >= MAX_OPEN:
                self.rejected += 1
                return {"client_id": cid, "mint": mint, "status": "rejected",
                        "reason": "max_open_positions"}
            effective = quote * (10_000 - CURVE_FEE_BPS) // 10_000
            tokens = vtok * effective // (vquo + effective)
            curve[0] -= tokens
            curve[1] += effective
            curve[2] -= tokens
            curve[3] += effective
            self.cash -= quote + TX_FEE
            seat = self.seats.get(mint)
            if seat is None:
                self.seats[mint] = [tokens, quote]
            else:
                seat[0] += tokens
                seat[1] += quote
            return {"client_id": cid, "mint": mint, "status": "filled",
                    "reason": None, "tokens": tokens, "quote": quote}
        # sell
        tokens = int(ticket["token_amount"])
        seat = self.seats.get(mint)
        if seat is None or tokens <= 0 or tokens > seat[0]:
            self.rejected += 1
            return {"client_id": cid, "mint": mint, "status": "rejected",
                    "reason": "insufficient_tokens"}
        gross = tokens * vquo // (vtok + tokens)
        net = gross * (10_000 - CURVE_FEE_BPS) // 10_000 - TX_FEE
        curve[0] += tokens
        curve[1] -= gross
        curve[2] += tokens
        curve[3] -= gross
        self.cash += net
        cost_part = seat[1] * tokens // seat[0]
        self.realized[mint] = self.realized.get(mint, 0) + (net - cost_part)
        seat[0] -= tokens
        seat[1] -= cost_part
        if seat[0] == 0:
            del self.seats[mint]
            if seat[1] <= 0:
                pass
            self.round_trips.add(mint)
        return {"client_id": cid, "mint": mint, "status": "filled",
                "reason": None, "tokens": tokens, "quote": net}

    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.seats.items():
            curve = self.reserves.get(mint)
            if curve is None:
                continue
            vtok, vquo, _rt, _rq = curve
            if vtok + tokens <= 0:
                continue
            gross = tokens * vquo // (vtok + tokens)
            total += gross * (10_000 - CURVE_FEE_BPS) // 10_000 - TX_FEE
        return total


def wire_event(ev):
    """Shape a dataset event into the harness batch event shape."""
    out = {"event": ev["event"], "mint": ev["mint"], "slot": ev["slot"],
           "block_time": ev.get("block_time")}
    if ev["event"] == "CreateEvent":
        out.update({
            "virtual_token_reserves": ev["virtual_token_reserves"],
            "virtual_quote_reserves": ev["virtual_sol_reserves"],
            "real_token_reserves": ev["real_token_reserves"],
            "real_quote_reserves": "0",
        })
    elif ev["event"] == "TradeEvent":
        out.update({
            "is_buy": ev["is_buy"],
            "sol_amount": ev["sol_amount"],
            "token_amount": ev["token_amount"],
            "user": ev["user"],
            "virtual_token_reserves": ev["virtual_token_reserves"],
            "virtual_quote_reserves": ev["virtual_sol_reserves"],
            "real_token_reserves": ev["real_token_reserves"],
            "real_quote_reserves": ev["real_sol_reserves"],
        })
    return out


def run_window(max_slots, parts, out_dir):
    events = load_events(parts, max_slots)
    if not events:
        print("no events loaded")
        return None
    slots = sorted({s for s, _ in events})
    by_slot = {}
    for slot, ev in events:
        by_slot.setdefault(slot, []).append(ev)

    bot_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "main.py")
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    env["MAKEFUN_OUTPUT_DIR"] = out_dir
    env.pop("ENTRY_OUT", None)
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", bot_path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env, cwd="/tmp")
    market = Market()
    equity_peak = int(START_SOL * LAMPORTS)
    max_dd = 0.0
    filled = 0
    distinct = set()
    seq = 0

    def send(obj):
        proc.stdin.write(json.dumps(obj, separators=(",", ":")) + "\n")
        proc.stdin.flush()

    def account_view():
        return {"cash_lamports": str(market.cash),
                "positions": [{"mint": m, "token_amount": str(t),
                               "cost_lamports": str(c)}
                              for m, (t, c) in market.seats.items()]}

    send(HELLO)
    for slot in slots:
        for ev in by_slot[slot]:
            market.apply_event(ev)
        fills = market.execute_due(slot)
        for fill in fills:
            if fill["status"] == "filled":
                filled += 1
                distinct.add(fill["mint"])
        touched_mints = {ev["mint"] for ev in by_slot[slot]} | set(market.seats)
        marks = [{"mint": m,
                  "slot": slot,
                  "virtual_token_reserves": str(market.reserves[m][0]),
                  "virtual_quote_reserves": str(market.reserves[m][1]),
                  "real_token_reserves": str(market.reserves[m][2]),
                  "real_quote_reserves": str(market.reserves[m][3])}
                 for m in sorted(touched_mints) if m in market.reserves]
        batch = {"type": "batch", "seq": seq, "slot": slot,
                 "events": [wire_event(ev) for ev in by_slot[slot]],
                 "marks": marks, "fills": fills, "account": account_view()}
        send(batch)
        seq += 1
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("bot died at slot %d; stderr:\n%s"
                               % (slot, proc.stderr.read()[-3000:]))
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq - 1, reply
        for order in reply["orders"]:
            market.queue(slot + LATENCY_SLOTS, order)
        eq = market.equity()
        if eq > equity_peak:
            equity_peak = eq
        dd = (equity_peak - eq) / equity_peak if equity_peak else 0.0
        if dd > max_dd:
            max_dd = dd

    send({"type": "done", "seq": seq, "account": account_view()})
    proc.stdin.close()
    err = proc.stderr.read()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError("bot exited %d; stderr:\n%s" % (rc, err[-3000:]))

    final_equity = market.equity()
    pnl_sol = (final_equity - int(START_SOL * LAMPORTS)) / LAMPORTS
    wins = sum(1 for v in market.realized.values() if v > 0)
    losses = sum(1 for v in market.realized.values() if v <= 0)
    win_rate = wins / (wins + losses) if (wins + losses) else 0.0
    summary_path = os.path.join(out_dir, "entry.txt")
    summary = open(summary_path).read() if os.path.exists(summary_path) else "(no summary)"
    result = {
        "slots": slots[-1] - slots[0],
        "events": len(events),
        "batches": seq,
        "fills": filled,
        "distinct_mints": len(distinct),
        "round_trips": len(market.round_trips),
        "rejected": market.rejected,
        "net_pnl_sol": round(pnl_sol, 6),
        "max_drawdown": round(max_dd, 4),
        "win_rate": round(win_rate, 3),
        "coins_won": wins,
        "coins_lost": losses,
        "open_seats": len(market.seats),
    }
    print(json.dumps(result, indent=2))
    print("--- bot summary ---")
    print(summary)
    tail = err.strip().splitlines()[-3:]
    if tail:
        print("--- bot stderr (tail) ---")
        print("\n".join(tail))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--slots", type=int, default=20000)
    parser.add_argument("--parts", default="0")
    parser.add_argument("--out-dir", default="/tmp/pumpfun-sim-out")
    args = parser.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    parts = [int(p) for p in args.parts.split(",")]
    run_window(args.slots, parts, args.out_dir)


if __name__ == "__main__":
    main()
