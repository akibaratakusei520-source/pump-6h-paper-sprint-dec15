"""Selective-momentum paper trader for the Pump.fun 6H replay.

Idea, in one paragraph: most new bonding-curve coins go nowhere, and the
round-trip cost (protocol + creator fees on both sides, plus a fixed tx fee
per order) is roughly 2.5% of stake, so spraying small buys at every launch
bleeds fees. This bot instead waits for evidence that other buyers are
already pushing a coin up -- sustained net buy volume from several distinct
wallets over about a minute, a moderate (not parabolic) price rise, and a
real reserve deep enough that a meaningful stake fits under the size cap --
then takes one small position per coin and manages it with a fixed take
profit, a fixed stop, a trailing exit once it has run, and a time stop.
Capital preservation first: stakes are tiny next to the 10 SOL bankroll, at
most five positions are open at once, and a coin is never re-entered.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
WINDOW_SLOTS = 75             # momentum window, in slots
MIN_BUY_VOL = 15 * SOL // 10  # at least 1.5 SOL of buys inside the window
MIN_BUY_SHARE = 0.85          # buys must dominate window volume
MIN_UNIQUE_BUYERS = 6         # distinct wallets behind those buys
MAX_SINGLE_SHARE = 0.55       # no single buy may be most of the volume
MIN_PRICE_RISE = 0.04         # price up at least 4% across the window
MAX_PRICE_RISE = 0.30         # ...but not already parabolic
MIN_REAL_RESERVE = 5 * SOL    # curve must hold at least 5 SOL for real
MAX_REAL_RESERVE = 60 * SOL   # ...and not be so mature the move is over
MIN_AGE_SLOTS = 60            # let the launch snipers finish first
MAX_AGE_SLOTS = 5000          # ignore stale coins

# --- sizing and exits --------------------------------------------------------
STAKE = 2 * SOL // 100        # 0.02 SOL per position
MIN_STAKE = 15 * SOL // 1000  # 0.015 SOL floor (guardrail needs >= 0.01)
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 800
TAKE_PROFIT = 0.06
STOP_LOSS = -0.04
TRAIL_ARM = 0.04              # trailing exit arms after +4%
TRAIL_DROP = 0.03             # ...and fires on a 3% fall from the peak
TIME_STOP_SLOTS = 600         # ~4 minutes, then leave whatever the price


class Coin:
    __slots__ = ("created_slot", "first_slot", "last_slot", "prices",
                 "window", "peak_ratio")

    def __init__(self, slot, created_slot):
        self.created_slot = created_slot
        self.first_slot = slot
        self.last_slot = slot
        self.prices = deque()   # (slot, price) samples, oldest first
        self.window = deque()   # (slot, signed_lamports, user) trades
        self.peak_ratio = 1.0   # best price/cost seen while held


coins = {}
entered = set()   # mints we have already bought once; never again
held_since = {}   # mint -> slot we first saw the position
first_slot = None

# Guardrail insurance: the final window is 6 hours, and ranking requires a
# round trip on at least 20 coins. If entries fall behind the pace that
# reaches 30 by the end of an ~100k-slot window, filters loosen and the
# stake drops to near the 0.01 SOL guardrail floor, so the extra trades
# cost as little as possible while keeping the entry eligible.
WINDOW_TOTAL_SLOTS = 100_000
PACE_TARGET = 30
LOOSE_STAKE = 12 * SOL // 1000


def behind_pace(slot):
    if first_slot is None:
        return False
    elapsed = min(slot - first_slot, WINDOW_TOTAL_SLOTS)
    return len(entered) < PACE_TARGET * elapsed / WINDOW_TOTAL_SLOTS - 2


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    """Fold this batch's trades into per-coin momentum stats."""
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            created = e["slot"] if e["event"] == "CreateEvent" else None
            coin = coins[mint] = Coin(slot, created)
        coin.last_slot = slot
        if e["event"] == "CreateEvent" and coin.created_slot is None:
            coin.created_slot = e["slot"]
        if e["event"] != "TradeEvent":
            continue
        amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
        signed = amount if e.get("is_buy") else -amount
        coin.window.append((slot, signed, e.get("user", "")))
        p = price_of(state.curves.get(mint))
        if p is not None:
            if not coin.prices or coin.prices[-1][0] < slot:
                coin.prices.append((slot, p))
            else:
                coin.prices[-1] = (slot, p)
        if mint not in touched:
            touched.append(mint)
    # Trim window/price history and forget dead coins we do not hold.
    cutoff = slot - WINDOW_SLOTS
    for mint in list(coins):
        coin = coins[mint]
        while coin.window and coin.window[0][0] < cutoff:
            coin.window.popleft()
        while len(coin.prices) > 2 and coin.prices[1][0] < cutoff:
            coin.prices.popleft()
        if (slot - coin.last_slot > 8000 and mint not in state.positions
                and mint not in entered):
            del coins[mint]
    return touched


def momentum_ok(coin, slot, loose=False):
    """True when the last WINDOW_SLOTS show broad, moderate buying."""
    min_vol = 8 * SOL // 10 if loose else MIN_BUY_VOL
    min_buyers = 4 if loose else MIN_UNIQUE_BUYERS
    min_share = 0.62 if loose else MIN_BUY_SHARE
    max_single = 0.70 if loose else MAX_SINGLE_SHARE
    rise_lo, rise_hi = (0.015, 0.45) if loose else (MIN_PRICE_RISE, MAX_PRICE_RISE)
    buy_vol = sell_vol = biggest = 0
    buyers = set()
    for _, signed, user in coin.window:
        if signed > 0:
            buy_vol += signed
            buyers.add(user)
            biggest = max(biggest, signed)
        else:
            sell_vol -= signed
    if buy_vol < min_vol or len(buyers) < min_buyers:
        return False
    if buy_vol / (buy_vol + sell_vol) < min_share:
        return False
    if biggest > max_single * buy_vol:
        return False
    if len(coin.prices) < 2:
        return False
    old_slot, old_price = coin.prices[0]
    new_price = coin.prices[-1][1]
    if slot - old_slot < WINDOW_SLOTS // 3 or old_price <= 0:
        return False
    rise = new_price / old_price - 1.0
    return rise_lo <= rise <= rise_hi


def exit_orders(state, slot, budget):
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    for mint, holding in list(state.positions.items()):
        if mint not in held_since:
            held_since[mint] = slot
        coin = coins.get(mint)
        p = price_of(state.curves.get(mint))
        if p is None or holding.token_amount <= 0 or mint in pending_sell:
            continue
        cost_price = holding.cost_lamports / holding.token_amount
        if cost_price <= 0:
            continue
        ratio = p / cost_price
        if coin is not None:
            coin.peak_ratio = max(coin.peak_ratio, ratio)
        peak = coin.peak_ratio if coin is not None else ratio
        gain = ratio - 1.0
        aged = slot - held_since[mint] >= TIME_STOP_SLOTS
        trailing = peak - 1.0 >= TRAIL_ARM and ratio <= peak * (1.0 - TRAIL_DROP)
        if gain >= TAKE_PROFIT or gain <= STOP_LOSS or trailing or aged:
            if len(orders) >= budget:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    for mint in list(held_since):
        if mint not in state.positions:
            del held_since[mint]
    return orders


def entry_orders(state, slot, touched, budget):
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    orders = []
    for mint in touched:
        if len(orders) >= budget or slots_free <= 0:
            break
        if mint in entered or mint in state.positions:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        loose = behind_pace(slot)
        age_base = coin.created_slot if coin.created_slot is not None else coin.first_slot
        age_lo, age_hi = (20, 8000) if loose else (MIN_AGE_SLOTS, MAX_AGE_SLOTS)
        if not age_lo <= slot - age_base <= age_hi:
            continue
        real_lo, real_hi = (2 * SOL, 80 * SOL) if loose else (MIN_REAL_RESERVE, MAX_REAL_RESERVE)
        if not real_lo <= curve.real_quote_reserves <= real_hi:
            continue
        if not momentum_ok(coin, slot, loose):
            continue
        amount = min(LOOSE_STAKE if loose else STAKE, state.max_buy_lamports(mint))
        if amount < (LOOSE_STAKE if loose else MIN_STAKE) or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        entered.add(mint)
        free -= amount + tx
        slots_free -= 1
    return orders


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = note_events(state, batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)
    orders += entry_orders(state, slot, touched, budget - len(orders))
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
