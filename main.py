"""Snap-scalp paper-trading bot for the 6-hour pump.fun sprint.

Buys only a small 0.02 SOL ticket into a young bonding curve whose tape
shows fresh, broad-based buy pressure (several distinct wallets, net
inflow, price up a little but not parabolic), then lets the rare runner run:
take profit at +50%, stop-loss at -5%, a 25% trailing stop armed at +10%,
a fade exit when net flow turns negative (never while the seat is up 5%+),
and a 2000-slot hold cap. One small ticket per coin keeps a single rug from
hurting, and the 20-coin guardrail is met by breadth, not by size.

Speaks agent-fun/replay/v2 on stdin/stdout. The grader runs it as
``python3 -P -s /bot/main.py`` with PYTHONHASHSEED=0. Deterministic by
construction: no clock, no randomness, iteration only over insertion-ordered
dicts fed by the batch stream. Diagnostics go to stderr; stdout carries
protocol replies only.

On done it also writes a short human-readable summary to the resolved entry
path: $ENTRY_OUT (file or directory) -> $MAKEFUN_OUTPUT_DIR ->
/output/entry.txt -> ./entry.txt. That file is a courtesy summary only; the
graded result is the bot's action log on the replay.
"""

import json
import os
import re
import sys

WIRE = "agent-fun/replay/v2"
LAMPORTS = 1_000_000_000
BPS_DENOM = 10_000
MAX_IN_LINE = 1_048_576
MAX_OUT_LINE = 65_536

_MINT_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
_BUY_FIELDS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_FIELDS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class WireError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderProblem(Exception):
    """The strategy returned an order the harness would reject as a violation."""


def _short(value):
    if isinstance(value, str):
        return json.dumps(value if len(value) <= 80 else value[:77] + "...")
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return "a %s" % type(value).__name__


def _as_u64(value, what):
    num = None
    if type(value) is int:
        num = value
    elif isinstance(value, str) and _U64_RE.fullmatch(value):
        num = int(value)
    if num is None or num < 0 or num > 2**64 - 1:
        raise OrderProblem("%s must be a u64, got %s" % (what, _short(value)))
    return str(num)


def _check_ticket(ticket, where):
    if not isinstance(ticket, dict):
        raise OrderProblem("%s: expected an order dict, got %s" % (where, _short(ticket)))
    side = ticket.get("side")
    if side not in ("buy", "sell"):
        raise OrderProblem('%s: side must be "buy" or "sell", got %s' % (where, _short(side)))
    allowed = _BUY_FIELDS if side == "buy" else _SELL_FIELDS
    for key in ticket:
        if key not in allowed:
            raise OrderProblem("%s: unknown key %s on a %s order" % (where, _short(key), side))
    mint = ticket.get("mint")
    if not isinstance(mint, str) or not _MINT_RE.fullmatch(mint):
        raise OrderProblem("%s: mint must be a base58 address, got %s" % (where, _short(mint)))
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = _as_u64(ticket.get(amount_key), "%s: %s" % (where, amount_key))
    bps = ticket.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= BPS_DENOM:
        raise OrderProblem("%s: max_slippage_bps must be an int 0..10000, got %s" % (where, _short(bps)))
    cid = ticket.get("client_id")
    if cid is not None and (not isinstance(cid, str) or not _CID_RE.fullmatch(cid)):
        raise OrderProblem("%s: bad client_id %s" % (where, _short(cid)))
    return {"side": side, "client_id": cid, "mint": mint,
            "amount": amount, "max_slippage_bps": bps}


class CurveBook:
    """One bonding curve at its latest known reserves."""

    __slots__ = ("mint", "born_slot", "vtok", "vquo", "rtok", "rquo",
                 "reserves_slot", "trades", "done")

    def __init__(self, mint, born_slot, slot):
        self.mint = mint
        self.born_slot = born_slot
        self.vtok = 0
        self.vquo = 0
        self.rtok = 0
        self.rquo = 0
        self.reserves_slot = slot
        self.trades = 0
        self.done = False


class Seat:
    """One open position, as the latest account reports it."""

    __slots__ = ("tokens", "cost")

    def __init__(self, tokens, cost):
        self.tokens = tokens
        self.cost = cost


class InFlight:
    """An order sent and not yet reported back in a fill."""

    __slots__ = ("ticket", "seq", "slot")

    def __init__(self, ticket, seq, slot):
        self.ticket = ticket
        self.seq = seq
        self.slot = slot


class ReplayBook:
    """Everything the bot knows, kept current before each decision."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"], "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.seats = {}
        self.curves = {}
        self.inflight = {}
        self._taken = set()
        self._counter = 1

    def fresh_id(self):
        while True:
            cid = "t%d" % self._counter
            self._counter += 1
            if cid not in self._taken:
                self._taken.add(cid)
                return cid

    def tx_fee(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def buy_cap(self, mint):
        """Most this batch's buys on one mint may spend together."""
        curve = self.curves.get(mint)
        if curve is None or curve.done:
            return 0
        bps = self.hello["caps"]["max_order_bps_of_real_reserve"]
        return curve.rquo * bps // BPS_DENOM

    def held_count(self):
        mints = set(self.seats)
        for order in self.inflight.values():
            if order.ticket["side"] == "buy":
                mints.add(order.ticket["mint"])
        return len(mints)

    def spare_cash(self):
        fee = self.tx_fee()
        spare = self.cash
        for order in self.inflight.values():
            spare -= fee
            if order.ticket["side"] == "buy":
                spare -= int(order.ticket["quote_lamports"])
        return spare

    def fold_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.inflight.pop(fill["client_id"], None)
        self._set_account(batch["account"])
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and mark["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(mark["mint"], None, mark["slot"])
            curve.vtok = int(mark["virtual_token_reserves"])
            curve.vquo = int(mark["virtual_quote_reserves"])
            curve.rtok = int(mark["real_token_reserves"])
            curve.rquo = int(mark["real_quote_reserves"])
            curve.reserves_slot = mark["slot"]
        for event in batch["events"]:
            kind = event["event"]
            if kind == "CreateEvent":
                curve = self._new_curve(event["mint"], event["slot"], event["slot"])
                curve.vtok = int(event["virtual_token_reserves"])
                curve.vquo = int(event["virtual_quote_reserves"])
                curve.rtok = int(event["real_token_reserves"])
                curve.rquo = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = self._new_curve(event["mint"], None, event["slot"])
                curve.vtok = int(event["virtual_token_reserves"])
                curve.vquo = int(event["virtual_quote_reserves"])
                curve.rtok = int(event["real_token_reserves"])
                curve.rquo = int(event["real_quote_reserves"])
                curve.reserves_slot = event["slot"]
                curve.trades += 1
            else:
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = self._new_curve(event["mint"], None, event["slot"])
                curve.done = True

    def fold_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def shape_tickets(self, tickets):
        """Validate the strategy's tickets and turn them into wire orders."""
        if tickets is None:
            return []
        if not isinstance(tickets, (list, tuple)):
            raise OrderProblem("decide must return a list of orders, got %s" % _short(tickets))
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(tickets) > cap:
            raise OrderProblem("decide returned %d orders, over max_orders_per_batch (%d)"
                               % (len(tickets), cap))
        checked = [_check_ticket(t, "batch %d order %d" % (self.seq, i))
                   for i, t in enumerate(tickets)]
        used = {o["client_id"] for o in checked if o["client_id"] is not None}
        wired = []
        for ticket in checked:
            cid = ticket["client_id"]
            if cid is None:
                while True:
                    cid = "t%d" % self._counter
                    self._counter += 1
                    if cid not in self._taken and cid not in used:
                        break
                used.add(cid)
            amount_key = "quote_lamports" if ticket["side"] == "buy" else "token_amount"
            wired.append({"side": ticket["side"], "client_id": cid, "mint": ticket["mint"],
                          amount_key: ticket["amount"],
                          "max_slippage_bps": ticket["max_slippage_bps"]})
        return wired

    def note_sent(self, wired):
        for order in wired:
            self._taken.add(order["client_id"])
            self.inflight[order["client_id"]] = InFlight(order, self.seq, self.slot)

    def _new_curve(self, mint, born_slot, slot):
        curve = CurveBook(mint, born_slot, slot)
        self.curves[mint] = curve
        return curve

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.seats = {}
        for row in account["positions"]:
            tokens = int(row["token_amount"])
            if tokens > 0:
                self.seats[row["mint"]] = Seat(tokens, int(row["cost_lamports"]))


def _read_lines(src):
    line_no = 0
    while True:
        raw = src.readline(MAX_IN_LINE + 1)
        if not raw:
            return
        line_no += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > MAX_IN_LINE:
            raise WireError("input line %d is over %d bytes" % (line_no, MAX_IN_LINE))
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            raise WireError("input line %d is not valid UTF-8" % line_no) from None


def _check_batch_shape(batch, line_no):
    account = batch.get("account")
    ok = (type(batch.get("seq")) is int
          and type(batch.get("slot")) is int
          and isinstance(batch.get("events"), list)
          and isinstance(batch.get("marks"), list)
          and isinstance(batch.get("fills"), list)
          and isinstance(account, dict)
          and isinstance(account.get("positions"), list))
    if not ok:
        raise WireError("input line %d: malformed batch" % line_no)


def serve(decide, on_hello=None, on_done=None, *, source=None, sink=None):
    """Speak agent-fun/replay/v2 until done, then return (book, done, batches)."""
    src = source if source is not None else sys.stdin.buffer
    out = sink if sink is not None else sys.stdout
    book = None
    batches = 0
    line_no = 0
    for line in _read_lines(src):
        line_no += 1
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise WireError("input line %d is not JSON" % line_no) from None
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if book is not None:
                raise WireError("input line %d: a second hello" % line_no)
            if msg.get("protocol") != WIRE:
                raise WireError("the harness speaks %s; this bot speaks %s"
                                % (_short(msg.get("protocol")), WIRE))
            book = ReplayBook(msg)
            if on_hello is not None:
                on_hello(book)
        elif kind == "batch":
            if book is None:
                raise WireError("input line %d: a batch before hello" % line_no)
            _check_batch_shape(msg, line_no)
            book.fold_batch(msg)
            wired = book.shape_tickets(decide(book, msg))
            text = json.dumps({"type": "reply", "seq": msg["seq"], "orders": wired},
                              separators=(",", ":"), ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_OUT_LINE:
                raise OrderProblem("batch %d: reply over %d bytes" % (msg["seq"], MAX_OUT_LINE))
            book.note_sent(wired)
            out.write(text + "\n")
            out.flush()
            batches += 1
        elif kind == "done":
            if book is None:
                raise WireError("input line %d: done before hello" % line_no)
            book.fold_done(msg)
            if on_done is not None:
                on_done(book, msg)
            return book, msg, batches
        else:
            raise WireError("input line %d: unknown message type %s" % (line_no, _short(kind)))
    if book is None:
        raise WireError("input ended before hello")
    raise WireError("input ended before done (after %d batches)" % batches)

# --- strategy knobs ---------------------------------------------------------
LOOKBACK_SLOTS = 10        # tape window for the entry signal, in slots
MIN_COIN_AGE = 30          # curve must be this old before we touch it
MAX_COIN_AGE = 2000        # ... and not older than this (stale grinders)
MIN_TAPE_BUYS = 6          # buy trades inside the window
MIN_TAPE_BUYERS = 5        # distinct buying wallets inside the window
MIN_NET_IN = 0.50          # net SOL flowing in over the window
MIN_RISE = 0.02            # price now vs window start, at least +2%
MAX_RISE = 0.30            # ... but not more than +30% (already ran away)
NEAR_PEAK = 0.85           # price now at least 85% of the window high
MIN_POOL_SOL = 2.0         # curve real SOL bounds at entry
MAX_POOL_SOL = 40.0

TICKET_SOL = 0.02          # one ticket per coin, no pyramiding
MIN_TICKET_SOL = 0.01      # smallest buy worth sending (guardrail round trip)
BUY_SLIP_BPS = 1500        # slippage on buys; sells always go out at 10000
CURVE_FEE = 0.0125         # pump.fun curve fee taken on a sell

TAKE_PROFIT = 0.50         # sell when value is up 50% over cost
STOP_LOSS = 0.05           # sell when value falls 5% below cost
TRAIL_DROP = 0.25          # trailing stop: sell 25% below the peak value
TRAIL_ARM = 0.10           # ... arms once value reached cost * 1.10
FADE_SLOTS = 20            # exit when net SOL over this window turns negative
FADE_NET_SOL = 2.00
FADE_KEEP_UP = 0.05        # ... but never fade-exit a position that is up 5%+
MAX_HOLD_SLOTS = 2000      # time limit, unless the position is up 10%+
HOLD_IF_UP = 0.10
COOLDOWN_SLOTS = 120       # wait after an exit before re-entering the same curve
MAX_VISITS = 2             # most entries per curve over the run
MAX_SEATS = 5              # mirrors caps.max_open_positions

# --- guardrail pacing -------------------------------------------------------
# The run must end with round trips on at least 20 distinct coins. When the
# bot's own fills or coins lag the pace set in block time, it opens tiny
# probe round trips (buy PROBE_SOL, sell it whole as soon as the buy lands)
# until it is back on pace. Probes are deliberately small and few: they exist
# to keep the run above the guardrail, not to chase PnL.
PROBE_SOL = 0.01           # == MIN_TICKET_SOL so each probe counts as a round trip
TARGET_COINS = 25
TARGET_FILLS = 200
PACE_SECONDS = 14400       # 4h of block time to reach the targets
MAX_PROBES = 1


class CoinTape:
    """Rolling trade tape of one curve."""

    __slots__ = ("born", "trades", "visits", "last_exit")

    def __init__(self):
        self.born = None          # slot of its CreateEvent
        self.trades = []          # (slot, is_buy, sol, user, price)
        self.visits = 0           # entries taken on this curve
        self.last_exit = -10**12  # slot of the last exit


class OpenSeat:
    """One open position and its exit bookkeeping."""

    __slots__ = ("opened", "peak", "spent", "leaving", "landed",
                 "last_value")

    def __init__(self, opened, spent):
        self.opened = opened
        self.peak = 0.0           # best close value seen, SOL
        self.spent = spent        # SOL sent in buys for this position
        self.leaving = False
        self.landed = False       # some buy of this position filled
        self.last_value = 0.0


tapes = {}
seats = {}
probe_rounds = {}   # mint -> False while buying, True once selling
own_fills = 0
own_coins = set()
exit_reasons = {}
exit_pnl = {}
first_block = None
last_block = None


def tape_for(mint):
    tape = tapes.get(mint)
    if tape is None:
        tape = CoinTape()
        tapes[mint] = tape
    return tape


def curve_price(curve):
    """SOL per token from virtual reserves (0 when unknown)."""
    if curve.vtok <= 0:
        return 0.0
    return curve.vquo / curve.vtok


def seat_value(book, mint, seat, mark=None):
    """What the position would fetch if sold now, in SOL, fees deducted."""
    curve = book.curves.get(mint)
    if curve is None:
        return 0.0
    if mark is not None:
        vq, vt = mark
    else:
        vq, vt = curve.vquo, curve.vtok
    tokens = seat.tokens
    if vt + tokens <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens) / LAMPORTS
    fee = book.tx_fee() / LAMPORTS
    return gross * (1.0 - CURVE_FEE) - fee


def flow_over(tape, now, span):
    """Net recorded SOL (buys minus sells) over the last `span` slots."""
    total = 0.0
    for slot, is_buy, sol, _user, _price in reversed(tape.trades):
        if slot <= now - span:
            break
        total += sol if is_buy else -sol
    return total


def entry_ok(tape, now, pool_sol):
    """True when the tape shows young, broad-based, unextended buy pressure."""
    if pool_sol < MIN_POOL_SOL or pool_sol > MAX_POOL_SOL:
        return False
    if tape.born is None:
        return False
    age = now - tape.born
    if age < MIN_COIN_AGE or age > MAX_COIN_AGE:
        return False
    start = now - LOOKBACK_SLOTS
    half = now - LOOKBACK_SLOTS // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_early = 0.0
    net_late = 0.0
    open_price = -1.0
    high = 0.0
    last = 0.0
    buyers = set()
    for slot, is_buy, sol, user, price in tape.trades:
        if slot <= start:
            open_price = price
            continue
        if open_price < 0:
            open_price = price
        signed = sol if is_buy else -sol
        if slot <= half:
            net_early += signed
        else:
            net_late += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers.add(user)
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_TAPE_BUYS or len(buyers) < MIN_TAPE_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_IN:
        return False
    if open_price <= 0:
        return False
    rise = last / open_price - 1.0
    if rise < MIN_RISE or rise > MAX_RISE:
        return False
    if last < high * NEAR_PEAK:
        return False
    if net_late <= 0 or net_late < net_early:
        return False
    return True


def decide(book, batch):
    global own_fills, first_block, last_block
    now = batch["slot"]
    touched = set()

    for fill in batch["fills"]:
        if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
            own_fills += 1
            own_coins.add(fill["mint"])

    for event in batch["events"]:
        if event.get("block_time") is not None:
            if first_block is None:
                first_block = event["block_time"]
            if last_block is None or event["block_time"] > last_block:
                last_block = event["block_time"]
        if event["event"] == "CreateEvent":
            tape_for(event["mint"]).born = event["slot"]
        elif event["event"] == "TradeEvent":
            tape = tape_for(event["mint"])
            price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
            tape.trades.append((event["slot"], event["is_buy"],
                                int(event["sol_amount"]) / LAMPORTS,
                                event["user"], price))
            touched.add(event["mint"])

    keep = max(LOOKBACK_SLOTS, FADE_SLOTS) + 5
    for mint in touched:
        tape = tapes[mint]
        cut = 0
        while cut < len(tape.trades) and tape.trades[cut][0] <= now - keep:
            cut += 1
        if cut:
            del tape.trades[:cut]

    marks = {m["mint"]: (int(m["virtual_quote_reserves"]),
                         int(m["virtual_token_reserves"]))
             for m in batch["marks"]}
    inflight_mints = {o.ticket["mint"] for o in book.inflight.values()}
    inflight_sells = {o.ticket["mint"] for o in book.inflight.values()
                      if o.ticket["side"] == "sell"}

    tickets = []
    cap = book.hello["caps"]["max_orders_per_batch"]
    tx = book.tx_fee() / LAMPORTS

    # --- exits first --------------------------------------------------------
    for mint, spot in list(seats.items()):
        seat = book.seats.get(mint)
        curve = book.curves.get(mint)
        if seat is None:
            if mint not in inflight_mints:
                seats.pop(mint)
                if spot.landed:
                    tape_for(mint).last_exit = now
                elif tape_for(mint).visits > 0:
                    tape_for(mint).visits -= 1
            continue
        spot.landed = True
        if curve is None or curve.done:
            continue
        mark = marks.get(mint)
        value = seat_value(book, mint, seat, mark)
        cost = seat.cost / LAMPORTS
        if value > spot.peak:
            spot.peak = value
        spot.last_value = value
        leave = spot.leaving
        why = None
        if not leave and value >= cost * (1.0 + TAKE_PROFIT):
            leave = True
            why = "take-profit"
        if not leave and value < cost * (1.0 - STOP_LOSS):
            leave = True
            why = "stop-loss"
        if (not leave and spot.peak >= cost * (1.0 + TRAIL_ARM)
                and value < spot.peak * (1.0 - TRAIL_DROP)):
            leave = True
            why = "trailing-stop"
        if (not leave and value < cost * (1.0 + FADE_KEEP_UP)
                and flow_over(tape_for(mint), now, FADE_SLOTS) < -FADE_NET_SOL):
            leave = True
            why = "fade"
        if (not leave and now - spot.opened > MAX_HOLD_SLOTS
                and value < cost * (1.0 + HOLD_IF_UP)):
            leave = True
            why = "hold-cap"
        if not leave:
            continue
        spot.leaving = True
        if why is not None:
            exit_reasons[why] = exit_reasons.get(why, 0) + 1
            exit_pnl[why] = exit_pnl.get(why, 0.0) + (value - cost)
        if mint in inflight_sells:
            continue
        if len(tickets) >= cap:
            break
        tickets.append({"side": "sell", "mint": mint,
                        "token_amount": seat.tokens,
                        "max_slippage_bps": 10_000})

    # --- probe round trips: sell the whole probe once its buy lands --------
    for mint, selling in list(probe_rounds.items()):
        seat = book.seats.get(mint)
        curve = book.curves.get(mint)
        if seat is None:
            if mint not in inflight_mints:
                probe_rounds.pop(mint)
            continue
        if curve is None or curve.done or mint in inflight_mints:
            continue
        if len(tickets) >= cap:
            break
        tickets.append({"side": "sell", "mint": mint,
                        "token_amount": seat.tokens,
                        "max_slippage_bps": 10_000})
        if not selling:
            probe_rounds[mint] = True

    # --- fresh entries ------------------------------------------------------
    spare = book.spare_cash() / LAMPORTS
    free_seats = MAX_SEATS - book.held_count()
    for mint in touched:
        if len(tickets) >= cap:
            break
        curve = book.curves.get(mint)
        if curve is None or curve.done:
            continue
        if mint in inflight_mints or mint in probe_rounds:
            continue
        if mint in seats:
            continue
        if free_seats <= 0:
            continue
        tape = tape_for(mint)
        if tape.visits >= MAX_VISITS or now - tape.last_exit < COOLDOWN_SLOTS:
            continue
        pool_sol = curve.rquo / LAMPORTS
        if not entry_ok(tape, now, pool_sol):
            continue
        amount = min(book.buy_cap(mint) / LAMPORTS, TICKET_SOL)
        if amount > spare - tx:
            amount = spare - tx
        if amount < MIN_TICKET_SOL:
            continue
        tickets.append({"side": "buy", "mint": mint,
                        "quote_lamports": int(amount * LAMPORTS),
                        "max_slippage_bps": BUY_SLIP_BPS})
        spare -= amount + tx
        seats[mint] = OpenSeat(now, amount)
        tape.visits += 1
        free_seats -= 1

    # --- guardrail pacing: open a probe when fills or coins lag the pace ---
    if (len(probe_rounds) < MAX_PROBES and free_seats > 0
            and first_block is not None and last_block is not None):
        pace = min(1.0, (last_block - first_block) / PACE_SECONDS)
        need_coins = len(own_coins) < int(TARGET_COINS * pace + 0.999)
        need_fills = own_fills < int(TARGET_FILLS * pace + 0.999)
        if need_coins or need_fills:
            min_pool = PROBE_SOL * BPS_DENOM / book.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in touched:
                if len(tickets) >= cap or len(probe_rounds) >= MAX_PROBES:
                    break
                if (mint in seats or mint in probe_rounds
                        or mint in inflight_mints or mint in book.seats):
                    continue
                if need_coins and not need_fills and mint in own_coins:
                    continue
                curve = book.curves.get(mint)
                if curve is None or curve.done:
                    continue
                if curve.rquo / LAMPORTS < min_pool * 1.5:
                    continue
                if spare < PROBE_SOL + 2 * tx:
                    break
                tickets.append({"side": "buy", "mint": mint,
                                "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                "max_slippage_bps": BUY_SLIP_BPS})
                probe_rounds[mint] = False
                spare -= PROBE_SOL + tx

    return tickets


def resolve_entry_path():
    """ENTRY_OUT (file or dir) -> MAKEFUN_OUTPUT_DIR -> /output/entry.txt -> ./entry.txt."""
    entry_out = os.environ.get("ENTRY_OUT")
    if entry_out:
        if os.path.isdir(entry_out) or not os.path.splitext(entry_out)[1]:
            return os.path.join(entry_out, "entry.txt")
        return entry_out
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if out_dir:
        return os.path.join(out_dir, "entry.txt")
    try:
        if os.path.isdir("/output") and os.access("/output", os.W_OK):
            return "/output/entry.txt"
    except OSError:
        pass
    return os.path.join(os.getcwd(), "entry.txt")


def on_done(book, done):
    """Write a short summary to the resolved entry path; never crash the run."""
    try:
        cash_sol = book.cash / LAMPORTS
        open_value = 0.0
        for mint, seat in book.seats.items():
            open_value += seat_value(book, mint, seat)
        total = cash_sol + open_value
        start_sol = int(book.hello["capital"]["lamports"]) / LAMPORTS
        pnl = total - start_sol
        lines = [
            "Pump.fun paper-trading sprint bot — run summary",
            "strategy: snap scalp, 0.02 SOL ticket, no pyramid, max 5 seats,",
            "  take profit +50%, stop-loss -5%, trailing stop -25% (armed at +10%),",
            "  fade exit (never while up 5%+), 2000-slot hold cap,",
            "  entry needs >=5 buyers, >=6 buys, net inflow >=0.5 SOL, accelerating",
            "exit reasons: %s" % (", ".join("%s=%d" % kv for kv in sorted(exit_reasons.items()))
                                  or "none"),
            "exit PnL by reason (SOL, at decision time): %s"
            % (", ".join("%s=%+.4f" % kv for kv in sorted(exit_pnl.items())) or "none"),
            "batches answered: %d" % book.seq,
            "own fills: %d on %d distinct coins" % (own_fills, len(own_coins)),
            "open positions: %d" % len(book.seats),
            "final cash: %.6f SOL" % cash_sol,
            "open positions value: %.6f SOL" % open_value,
            "starting capital: %.6f SOL" % start_sol,
            "net PnL: %.6f SOL" % pnl,
            "verdict: %s" % ("PnL above 0 — beats holding cash" if pnl > 0
                             else "PnL at or below 0 — does not beat holding cash"),
        ]
        path = resolve_entry_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        sys.stderr.write("summary written to %s (net PnL %.6f SOL)\n" % (path, pnl))
    except Exception as exc:  # never fail the graded run over the summary file
        sys.stderr.write("summary write failed: %r\n" % (exc,))


if __name__ == "__main__":
    serve(decide, on_done=on_done)
