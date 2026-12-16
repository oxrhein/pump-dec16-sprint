"""Early-flow grid bot for the pump.fun 6h paper sprint.

Most launches die; the ones that pay show it early in the flow, not in
the name. This bot watches every CreateEvent and its TradeEvents and
only spends when a coin has already proven demand: at least a dozen
distinct buyers, buy flow dominating sell flow, the curve in its early
grid stage (real reserves a few SOL, price up from launch but nowhere
near mooned), and the creator not dumping into the first minutes.
Stake is small and capped by the 1%-of-real-reserves order limit, so
five slots rotate through many coins instead of marrying one.

Exits are mechanical: +60% take-profit, -35% stop, a trailing exit
once a coin has run +40% and gives back a quarter of its peak, and a
one-hour time stop for positions that never got going. Cash that
never finds proven flow simply stays cash, which beats the median
launch by construction.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

STAKE = SOL // 12               # ~0.083 SOL target stake per coin
MIN_BUY = SOL // 100            # harness minimum buy: 0.01 SOL
MIN_BUYERS = 12                 # distinct buyers before we spend
MIN_FLOW_RATIO = 1.6            # buy SOL / sell SOL so far
MIN_REAL_SOL = 3 * SOL          # grid stage floor: real reserves
MAX_REAL_SOL = 35 * SOL         # past this the easy multiple is gone
MIN_RUN = 1.15                  # price vs launch: at least +15%
MAX_RUN = 4.0                   # ...but not already 4x
MAX_AGE_SLOTS = 4500            # decide within ~30 min of creation
MAX_DEV_BUY = 3 * SOL           # creator buying more than this: skip
TAKE_PROFIT = 1.60              # sell at +60% over cost
STOP = 0.65                     # sell at -35% under cost
TRAIL_ARM = 1.40                # trailing exit arms at +40%
TRAIL_GIVEBACK = 0.75           # sell after giving back to 75% of peak
TIME_STOP_SLOTS = 9000          # ~1h at 0.4s/slot: dead positions go back to cash
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 4000


class Track:
    """Per-mint flow bookkeeping built from the event stream."""

    __slots__ = ("created_slot", "creator", "launch_price", "buyers",
                 "buy_sol", "sell_sol", "dev_buy", "dev_sold", "decided",
                 "bought_slot", "peak_ratio")

    def __init__(self, slot, creator, price):
        self.created_slot = slot
        self.creator = creator
        self.launch_price = price
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.dev_buy = 0
        self.dev_sold = False
        self.decided = False
        self.bought_slot = None
        self.peak_ratio = 1.0


tracks = {}


def curve_price(curve):
    """Lamports per token base unit from virtual reserves, or None."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            price = curve_price(state.curves.get(mint))
            tracks[mint] = Track(event["slot"], event.get("creator"), price)
        elif kind == "TradeEvent":
            track = tracks.get(mint)
            if track is None:
                track = tracks[mint] = Track(event["slot"], event.get("creator"), None)
            amount = int(event["sol_amount"])
            if event["is_buy"]:
                track.buyers.add(event["user"])
                track.buy_sol += amount
                if event["user"] == track.creator:
                    track.dev_buy += amount
            else:
                track.sell_sol += amount
                if event["user"] == track.creator:
                    track.dev_sold = True
            if track.launch_price is None:
                track.launch_price = curve_price(state.curves.get(mint))


def position_ratio(state, mint):
    """Current value / cost for a held mint, or None if not priceable."""
    holding = state.positions.get(mint)
    price = curve_price(state.curves.get(mint))
    if holding is None or price is None or holding.cost_lamports <= 0:
        return None
    return holding.token_amount * price / holding.cost_lamports


def exits(state):
    orders = []
    for mint, holding in sorted(state.positions.items()):
        if holding.token_amount <= 0:
            continue
        ratio = position_ratio(state, mint)
        if ratio is None:
            continue
        track = tracks.get(mint)
        if track is not None:
            track.peak_ratio = max(track.peak_ratio, ratio)
        held_slots = state.slot - (track.bought_slot if track and track.bought_slot else state.slot)
        sell = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP
            or (track is not None and track.peak_ratio >= TRAIL_ARM
                and ratio <= track.peak_ratio * TRAIL_GIVEBACK)
            or (held_slots >= TIME_STOP_SLOTS and ratio < 1.10)
        )
        if sell:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def proven(state, mint, track):
    """Has this coin shown the early demand the strategy pays for?"""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or track.decided:
        return False
    if state.slot - track.created_slot > MAX_AGE_SLOTS:
        track.decided = True
        return False
    if len(track.buyers) < MIN_BUYERS:
        return False
    if track.buy_sol < MIN_FLOW_RATIO * max(1, track.sell_sol):
        return False
    if track.dev_sold or track.dev_buy > MAX_DEV_BUY:
        return False
    if not (MIN_REAL_SOL <= curve.real_quote_reserves <= MAX_REAL_SOL):
        return False
    price = curve_price(curve)
    if price is None or not track.launch_price:
        return False
    run = price / track.launch_price
    return MIN_RUN <= run <= MAX_RUN


def entries(state, selling):
    caps = state.hello["caps"]
    slots = caps["max_open_positions"] - state.committed_position_count() + len(selling)
    if slots <= 0:
        return []
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    # Strongest flow first: most distinct buyers, then most buy SOL.
    candidates = [
        (len(t.buyers), t.buy_sol, mint)
        for mint, t in tracks.items()
        if mint not in state.positions and proven(state, mint, t)
    ]
    candidates.sort(reverse=True)
    orders = []
    for _buyers, _flow, mint in candidates:
        if len(orders) >= slots or len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(STAKE, cap)
        if amount < MIN_BUY or free < amount + tx:
            continue
        track = tracks[mint]
        track.decided = True
        track.bought_slot = state.slot
        track.peak_ratio = 1.0
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
    return orders


def on_batch(state, batch):
    observe(state, batch)
    sell_orders = exits(state)
    selling = {o["mint"] for o in sell_orders}
    return sell_orders + entries(state, selling)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
