#!/usr/bin/env python3
"""Pump.fun 6H paper sprint bot (Dec 24 window).

Idea: fresh coins die quietly or run on visible buy pressure.
This bot only follows pressure it can measure in the replay
itself: net SOL flow into a curve over its first batches,
several distinct buyers, and a price already lifting off the
creation level. It stakes small, exits on a fast double, a
hard stop, or a short clock, and never averages down.
Paper money only, fully deterministic.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
STAKE = LAMPORTS // 25            # 0.04 SOL per idea
MIN_BUY = LAMPORTS // 200         # 0.005 SOL floor to matter
TAKE_PROFIT = 2.1                 # sell into a double
STOP_LOSS = 0.55                  # cut a failed launch fast
MAX_HOLD_BATCHES = 900            # time stop, in batches
FLOW_WINDOW = 24                  # batches of flow memory
MIN_NET_FLOW = LAMPORTS // 2      # 0.5 SOL net buying seen
MIN_BUYERS = 5
MAX_SLOTS_USED = 12

flow = {}        # mint -> deque of (batch_seq, signed lamports)
buyers = {}      # mint -> set of buyer wallets seen
first_price = {}  # mint -> first virtual price observed
entered_at = {}  # mint -> batch seq of our buy decision
decided = set()  # mints already bought or passed for good


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(batch):
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            flow.setdefault(mint, deque(maxlen=FLOW_WINDOW))
            buyers.setdefault(mint, set())
            continue
        if event["event"] != "TradeEvent":
            continue
        signed = int(event["sol_amount"])
        if not event["is_buy"]:
            signed = -signed
        else:
            buyers.setdefault(mint, set()).add(event["user"])
        flow.setdefault(mint, deque(maxlen=FLOW_WINDOW)).append(signed)
        touched.append(mint)
    return touched


def net_flow(mint):
    return sum(flow.get(mint, ()))


def exit_orders(state, batch):
    orders = []
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price is None or holding.token_amount <= 0:
            continue
        entry_value = holding.cost_lamports
        now_value = price * holding.token_amount
        age = batch["seq"] - entered_at.get(mint, batch["seq"])
        if now_value >= entry_value * TAKE_PROFIT:
            reason = "take"
        elif now_value <= entry_value * STOP_LOSS:
            reason = "stop"
        elif age >= MAX_HOLD_BATCHES:
            reason = "time"
        elif net_flow(mint) < -LAMPORTS // 4:
            reason = "flow"
        else:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": 3000,
            "client_id": f"sell-{reason}-{batch['seq']}",
        })
        entered_at.pop(mint, None)
    return orders


def entry_orders(state, batch, touched, budget):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = min(caps["max_open_positions"], MAX_SLOTS_USED)
    slots -= state.committed_position_count()
    orders = []
    ranked = sorted(set(touched), key=lambda m: -net_flow(m))
    for mint in ranked:
        if len(orders) >= budget or slots <= 0:
            break
        if mint in decided or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        if curve is None or curve.complete or price is None:
            continue
        if mint not in first_price:
            first_price[mint] = price
            continue
        lift = price / first_price[mint] if first_price[mint] > 0 else 1.0
        if net_flow(mint) < MIN_NET_FLOW:
            continue
        if len(buyers.get(mint, ())) < MIN_BUYERS:
            continue
        if lift < 1.15 or lift > 4.0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        decided.add(mint)
        entered_at[mint] = batch["seq"]
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": 2500,
            "client_id": f"buy-{batch['seq']}-{len(orders)}",
        })
        free -= amount + tx
        slots -= 1
    return orders


def on_batch(state, batch):
    touched = note_events(batch)
    caps = state.hello["caps"]
    sells = exit_orders(state, batch)
    budget = caps["max_orders_per_batch"] - len(sells)
    buys = entry_orders(state, batch, touched, max(0, budget))
    return sells + buys


if __name__ == "__main__":
    makefun_bot.run(on_batch)

# Second revision Dec 25: flow, buyer count and price lift
# must agree before entry; exits checked before new buys so
# a dying launch frees its slot in the same batch.
