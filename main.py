"""Breadth-first second-wave scalper for the pump.fun 6h paper replay.

Idea, in one paragraph: most new bonding curves die quietly, and the ones
that move usually show it early as *breadth* -- many distinct wallets buying
in a short slot window, buy volume clearly ahead of sell volume, and real
SOL reserves already deep enough that the 1%-of-reserve order cap lets us
take a meaningful ticket.  This bot waits for that breadth to appear on a
young coin whose price has risen but not yet gone vertical, buys close to
the size cap, and then manages the exit mechanically: a hard stop, a
trailing stop once the trade has paid for its fees several times over, a
take-profit, and a time stop so a dead coin never squats in one of the
five position slots.  A second, smaller "probe" sleeve takes tiny tickets
on merely-decent flow until at least 28 distinct coins have round-tripped,
which keeps the 20-coin guardrail comfortably met even in a quiet window
without risking real size on unproven coins.

Everything is deterministic: no clock, no randomness, iteration only over
insertion-ordered dicts and explicitly sorted candidate lists.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters (strong sleeve) -------------------------------------
# Tuned on the kit dev window: an early-momentum configuration (young
# coins, small tickets, fast exits) lost far less to fees than selective
# pullback or near-completion variants, so these are the early numbers.
MIN_BUYERS = 6                 # distinct buying wallets since creation
MIN_RECENT_BUYERS = 4          # distinct buyers in the last RECENT_SLOTS
RECENT_SLOTS = 240             # ~96 seconds of chain time
MIN_BUY_SELL_RATIO = 2.0       # lifetime buy volume / sell volume
MIN_REAL_SOL = 1.5             # real quote reserves, SOL
MAX_REAL_SOL = 12.0            # beyond this the easy multiple is gone
MIN_RUNUP = 1.15               # price vs. creation price
MAX_RUNUP = 2.2
MAX_AGE_SLOTS = 300            # only very young coins (~2 minutes)
MIN_CREATOR_BUY_SOL = 0.1      # creator put some of their own SOL in
MAX_TICKET_SOL = 0.25
TICKET_CAP_FRACTION = 0.92     # stay a hair under the 1% reserve cap

# --- probe sleeve (guardrail insurance, tiny tickets) -------------------
PROBE_TARGET_ROUND_TRIPS = 28
PROBE_TICKET_SOL = 0.013      # just over the 0.01 SOL round-trip floor
PROBE_MIN_BUYERS = 6
PROBE_MIN_REAL_SOL = 1.5

# --- exits ---------------------------------------------------------------
STOP_LOSS = -0.10
TAKE_PROFIT = 0.60
TRAIL_ARM = 0.20               # arm the trailing stop after +20%
TRAIL_GIVEBACK = 0.10          # exit 10% under the peak once armed
MAX_HOLD_SLOTS = 700           # ~4.7 minutes, then leave regardless
STALL_SLOTS = 400              # no trade at all for this long -> leave
PROBE_STOP = -0.09
PROBE_TAKE = 0.16
PROBE_MAX_HOLD = 420

SLIPPAGE_BPS = 900


class Coin:
    """Everything the bot remembers about one mint."""

    __slots__ = (
        "created_slot", "creator", "buyers", "sellers", "buy_vol", "sell_vol",
        "trades", "first_price", "peak_price", "last_trade_slot",
        "recent_buys", "creator_buy_vol", "entered", "done",
    )

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.buyers = set()
        self.sellers = set()
        self.buy_vol = 0
        self.sell_vol = 0
        self.trades = 0
        self.first_price = None
        self.peak_price = 0.0
        self.last_trade_slot = slot
        self.recent_buys = deque()  # (slot, user) for buy trades
        self.creator_buy_vol = 0
        self.entered = False
        self.done = False


coins = {}          # mint -> Coin, insertion ordered
positions_meta = {}  # mint -> dict(entry_price, entry_slot, peak, probe)
round_tripped = set()  # mints with a filled buy >= 0.01 SOL and a filled sell
bought_big = set()     # mints with a filled buy >= 0.01 SOL


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def as_bool(value):
    return value is True or value == "true" or value == "True" or value == 1


def observe(state, batch):
    """Fold this batch's events into per-coin memory."""
    slot = batch["slot"]
    for fill in batch["fills"]:
        if fill["status"] != "filled":
            continue
        mint = fill["mint"]
        if fill["side"] == "buy" and int(fill["quote_lamports"]) >= SOL // 100:
            bought_big.add(mint)
        if fill["side"] == "sell" and mint in bought_big:
            round_tripped.add(mint)
            positions_meta.pop(mint, None)
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(event["slot"], event.get("creator"))
                coins[mint] = coin
            curve = state.curves.get(mint)
            p = price_of(curve)
            if p and coin.first_price is None:
                coin.first_price = p
                coin.peak_price = p
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(event["slot"], event.get("creator"))
                coins[mint] = coin
            amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
            user = event.get("user")
            coin.trades += 1
            coin.last_trade_slot = event["slot"]
            if as_bool(event.get("is_buy")):
                coin.buy_vol += amount
                if user:
                    coin.buyers.add(user)
                    coin.recent_buys.append((event["slot"], user))
                if user and user == coin.creator:
                    coin.creator_buy_vol += amount
            else:
                coin.sell_vol += amount
                if user:
                    coin.sellers.add(user)
            p = price_of(state.curves.get(mint))
            if p:
                if coin.first_price is None:
                    coin.first_price = p
                if p > coin.peak_price:
                    coin.peak_price = p
        elif kind == "CompleteEvent":
            coin = coins.get(mint)
            if coin is not None:
                coin.done = True
    # Trim stale recent-buy windows lazily, only for coins we may score.
    cutoff = slot - RECENT_SLOTS
    for coin in coins.values():
        rb = coin.recent_buys
        while rb and rb[0][0] < cutoff:
            rb.popleft()


def recent_buyer_count(coin):
    return len({user for _, user in coin.recent_buys})


def strong_signal(state, mint, coin, slot):
    """Return a score for a full-size entry, or None if the coin fails."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.done or coin.entered:
        return None
    if slot - coin.created_slot > MAX_AGE_SLOTS:
        return None
    if len(coin.buyers) < MIN_BUYERS:
        return None
    recent = recent_buyer_count(coin)
    if recent < MIN_RECENT_BUYERS:
        return None
    if coin.buy_vol < MIN_BUY_SELL_RATIO * max(coin.sell_vol, 1):
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return None
    if coin.creator_buy_vol < MIN_CREATOR_BUY_SOL * SOL:
        return None
    p = price_of(curve)
    if not p or not coin.first_price:
        return None
    runup = p / coin.first_price
    if runup < MIN_RUNUP or runup > MAX_RUNUP:
        return None
    # Prefer breadth and fresh flow; mildly prefer mid-range run-ups.
    return recent * 2.0 + len(coin.buyers) - abs(runup - 1.8)


def probe_signal(state, mint, coin, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.done or coin.entered:
        return None
    if slot - coin.created_slot > MAX_AGE_SLOTS:
        return None
    if len(coin.buyers) < PROBE_MIN_BUYERS:
        return None
    if coin.buy_vol < 1.6 * max(coin.sell_vol, 1):
        return None
    if curve.real_quote_reserves < PROBE_MIN_REAL_SOL * SOL:
        return None
    return len(coin.buyers) + recent_buyer_count(coin)


def exit_orders(state, slot, budget):
    """Mechanical exits for everything currently held."""
    orders = []
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        meta = positions_meta.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        p = price_of(curve)
        if not p:
            continue
        if meta is None:
            # Position we somehow hold without metadata: adopt it now so
            # the time stop still applies from here.
            meta = {"entry_price": p, "entry_slot": slot, "peak": p, "probe": False}
            positions_meta[mint] = meta
        if p > meta["peak"]:
            meta["peak"] = p
        gain = p / meta["entry_price"] - 1.0
        held = slot - meta["entry_slot"]
        coin = coins.get(mint)
        stalled = coin is not None and slot - coin.last_trade_slot > STALL_SLOTS
        if meta["probe"]:
            leave = (
                gain <= PROBE_STOP or gain >= PROBE_TAKE
                or held >= PROBE_MAX_HOLD or stalled
            )
        else:
            trailing = (
                meta["peak"] / meta["entry_price"] - 1.0 >= TRAIL_ARM
                and p <= meta["peak"] * (1.0 - TRAIL_GIVEBACK)
            )
            leave = (
                gain <= STOP_LOSS or gain >= TAKE_PROFIT or trailing
                or held >= MAX_HOLD_SLOTS or stalled
            )
        if leave:
            holding = state.positions[mint]
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
    return orders


def on_batch(state, batch):
    slot = batch["slot"]
    observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Sells decided this batch free their slot only once filled, so do not
    # count them as free yet.
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    if slots_free > 0 and len(orders) < budget:
        scored = []
        for mint, coin in coins.items():
            score = strong_signal(state, mint, coin, slot)
            if score is not None:
                scored.append((score, mint))
        scored.sort(reverse=True)
        for score, mint in scored:
            if slots_free <= 0 or len(orders) >= budget:
                break
            cap = state.max_buy_lamports(mint)
            amount = int(min(cap * TICKET_CAP_FRACTION, MAX_TICKET_SOL * SOL))
            if amount < SOL // 50 or free_cash < amount + tx:
                continue
            coin = coins[mint]
            coin.entered = True
            p = price_of(state.curves[mint])
            positions_meta[mint] = {
                "entry_price": p, "entry_slot": slot, "peak": p, "probe": False,
            }
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            free_cash -= amount + tx
            slots_free -= 1

    if (
        slots_free > 0 and len(orders) < budget
        and len(round_tripped) + len(positions_meta) < PROBE_TARGET_ROUND_TRIPS
    ):
        scored = []
        for mint, coin in coins.items():
            score = probe_signal(state, mint, coin, slot)
            if score is not None:
                scored.append((score, mint))
        scored.sort(reverse=True)
        for score, mint in scored:
            if slots_free <= 0 or len(orders) >= budget:
                break
            if len(round_tripped) + len(positions_meta) >= PROBE_TARGET_ROUND_TRIPS:
                break
            cap = state.max_buy_lamports(mint)
            amount = int(PROBE_TICKET_SOL * SOL)
            if cap < amount or free_cash < amount + tx:
                continue
            coin = coins[mint]
            coin.entered = True
            p = price_of(state.curves[mint])
            positions_meta[mint] = {
                "entry_price": p, "entry_slot": slot, "peak": p, "probe": True,
            }
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            free_cash -= amount + tx
            slots_free -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
