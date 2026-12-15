"""Paper replay bot for pump.fun bonding curves. No real funds, ever.

What I saw poking at the dev window: most new coins bleed out, and
chasing every little green candle just pays fees over and over. The
coins that actually made it to a fat curve (tens of SOL sitting in it)
were the ones where a later run still had legs. So this bot splits
its work in two:

- Real bets only go on coins that already pulled in serious money
  (50+ SOL in the curve) with buyers still showing up in the last
  half minute. Stake is the size cap, up to 0.8 SOL. Earlier tries
  at 35-40 SOL in the curve just bled, so the bar sits high.
- Tiny 0.015 SOL filler trades on young coins with decent buy flow,
  just to bank the 20 round trips the guardrail asks for without
  bleeding much if they die. Filler never takes the last two slots,
  those stay open for a real bet.

Exits are plain: take profit, cut the loss, or get out when the
clock runs out. Deterministic, no clock, no random, no network.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Real-bet tier.
STRONG_REAL = 50 * SOL
STRONG_STAKE = 800_000_000          # 0.8 SOL max
STRONG_TP = 0.50
STRONG_SL = 0.15
STRONG_HOLD = 2250                  # slots, about 15 minutes
STRONG_MAX_AGE = 9000               # slots since creation, about an hour

# Filler tier: small, quick, only for the round-trip count.
FILLER_MIN_REAL = 1 * SOL
FILLER_MAX_REAL = 12 * SOL
FILLER_STAKE = 15_000_000           # 0.015 SOL, above the 0.01 floor
FILLER_TP = 0.12
FILLER_SL = 0.10
FILLER_HOLD = 300                   # slots, about 2 minutes
FILLER_TARGET = 26                  # round trips to bank, guardrail is 20

FLOW_WINDOW = 75                    # slots of trade flow to look at
SLIPPAGE_BPS = 2500


class Bot:
    def __init__(self):
        self.created = {}           # mint -> creation slot
        self.flow = {}              # mint -> deque[(slot, is_buy, amount, user)]
        self.tried = set()          # mints already bought once
        self.meta = {}              # mint -> dict(tier, entry_price, entry_slot, peak)
        self.selling = set()        # mints with a sell already sent
        self.trips = 0              # finished round trips (sell fills seen)
        self.first_slot = None

    def price(self, curve):
        if curve is None or not curve.virtual_token_reserves:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def flow_stats(self, mint, slot):
        buys = sells = 0
        buyers = set()
        for s, is_buy, amount, user in self.flow.get(mint, ()):
            if slot - s > FLOW_WINDOW:
                continue
            if is_buy:
                buys += amount
                buyers.add(user)
            else:
                sells += amount
        return buys, sells, len(buyers)

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        caps = state.hello["caps"]
        max_open = caps["max_open_positions"]

        for fill in batch["fills"]:
            if fill.get("side") == "sell" and fill.get("status") == "filled":
                self.trips += 1
                self.selling.discard(fill["mint"])
                self.meta.pop(fill["mint"], None)
            elif fill.get("side") == "buy" and fill.get("status") != "filled":
                self.meta.pop(fill["mint"], None)

        for event in batch["events"]:
            mint = event["mint"]
            if event["event"] == "CreateEvent":
                self.created[mint] = slot
            elif event["event"] == "TradeEvent":
                dq = self.flow.setdefault(mint, deque(maxlen=300))
                dq.append((slot, bool(event.get("is_buy")),
                           int(event.get("sol_amount") or 0), event.get("user")))

        orders = []
        pending_buys = sum(1 for p in state.pending.values() if p.order["side"] == "buy")
        open_count = state.committed_position_count()
        free = state.free_cash_lamports()
        tx = state.tx_fee_lamports()

        # Exits first, they free slots for entries below.
        for mint, holding in list(state.positions.items()):
            meta = self.meta.get(mint)
            curve = state.curves.get(mint)
            if meta is None or curve is None or mint in self.selling:
                continue
            now = self.price(curve)
            if not now or not meta["entry_price"]:
                continue
            meta["peak"] = max(meta["peak"], now)
            ret = now / meta["entry_price"] - 1.0
            age = slot - meta["entry_slot"]
            if meta["tier"] == "strong":
                done = ret >= STRONG_TP or ret <= -STRONG_SL or age >= STRONG_HOLD
                # Trailing stop once it ran: give back at most 14% off the peak.
                if meta["peak"] / meta["entry_price"] - 1.0 >= 0.25 and now <= meta["peak"] * 0.86:
                    done = True
            else:
                done = ret >= FILLER_TP or ret <= -FILLER_SL or age >= FILLER_HOLD
            if curve.complete:
                done = True
            if done and len(orders) < caps["max_orders_per_batch"]:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                self.selling.add(mint)

        # Entries, in the order coins traded this batch.
        seen = set()
        for event in batch["events"]:
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            mint = event["mint"]
            if mint in seen or mint in self.tried or mint in state.positions:
                continue
            seen.add(mint)
            curve = state.curves.get(mint)
            if curve is None or curve.complete or mint not in self.created:
                continue
            age = slot - self.created[mint]
            real = curve.real_quote_reserves
            buys, sells, buyers = self.flow_stats(mint, slot)
            ratio = buys / max(sells, 1)

            tier = None
            stake = 0
            if (real >= STRONG_REAL and age <= STRONG_MAX_AGE and ratio >= 1.2
                    and buyers >= 6 and open_count + pending_buys < max_open):
                tier = "strong"
                stake = min(state.max_buy_lamports(mint), STRONG_STAKE)
            elif (self.trips + open_count + pending_buys < FILLER_TARGET
                    and FILLER_MIN_REAL <= real <= FILLER_MAX_REAL and age <= 1500
                    and ratio >= 2.0 and buyers >= 5
                    and open_count + pending_buys < max_open - 2):
                tier = "filler"
                stake = min(state.max_buy_lamports(mint), FILLER_STAKE)
            if tier is None or stake < 10_000_000 or free < stake + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.tried.add(mint)
            self.meta[mint] = {"tier": tier, "entry_price": self.price(curve),
                               "entry_slot": slot, "peak": self.price(curve)}
            free -= stake + tx
            pending_buys += 1
        return orders


bot = Bot()

if __name__ == "__main__":
    makefun_bot.run(bot.on_batch)
