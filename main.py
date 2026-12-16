#!/usr/bin/env python3
"""Wide-wallet dip-bounce bot for the agent-fun/replay/v2 hello/batch protocol.

Two books share the five open-position slots the harness allows:

* Main book (~0.03 SOL): only coins at least 20 distinct wallets have
  traded.  Buy a real pullback from the coin's peak once buyers have
  visibly stepped back in, take +30%, cut at -8%, and give a flat
  position a long fade window before giving up on it (an earlier,
  tighter fade window kept exiting just before the bounce resumed).
* Probe book (0.0105 SOL): small round trips whose job is the
  20-distinct-coin guardrail, aiming for ~25 distinct coins by hour
  four.  Probes now need a confirmed bounce too (no catching falling
  coins just to tick the counter) and run to a higher +45% target so
  the winners can carry the round-trip fees, which eat roughly 4-5%
  of a probe.  A probe never takes a wide-wallet coin whose pullback
  is still forming -- that coin belongs to the main book.

Everything is a pure function of the batch stream: no clock, no
environment, no randomness, sorted iteration wherever a choice is
made, so two executions emit byte-identical orders.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MAIN_QUOTE = 30_000_000          # 0.030 SOL main-book ticket
MAIN_MIN_QUOTE = 21_000_000      # below this the main edge is not worth a slot
PROBE_QUOTE = 10_500_000         # 0.0105 SOL probe ticket (guardrail floor 0.01)
MAIN_WALLETS = 20                # distinct-wallet bar for the main book
PROBE_WALLETS = 8                # distinct-wallet bar for a probe
DISTINCT_GOAL = 25               # distinct round trips wanted by hour four
SLOT_SECONDS = 0.4               # nominal Solana slot time, for age maths
WINDOW_SLOTS = 54_000            # six hours of slots, nominally
MAX_ORDERS = 16                  # harness cap per batch reply


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Everything remembered about one mint seen in the event stream."""

    __slots__ = (
        "mint", "wallets", "peak_px", "peak_slot", "low_px", "low_slot",
        "last_px", "last_slot", "first_slot", "real_quote", "complete",
        "recent", "buy_tape", "trades",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.wallets = set()
        self.peak_px = 0.0
        self.peak_slot = slot
        self.low_px = 0.0
        self.low_slot = slot
        self.last_px = 0.0
        self.last_slot = slot
        self.first_slot = slot
        self.real_quote = 0
        self.complete = False
        self.recent = deque(maxlen=24)    # (slot, price) tape
        self.buy_tape = deque(maxlen=24)  # (slot, is_buy, sol_lamports)
        self.trades = 0

    def observe(self, slot, px, real_quote):
        if px <= 0:
            return
        self.last_px = px
        self.last_slot = slot
        if real_quote:
            self.real_quote = real_quote
        if px >= self.peak_px:
            self.peak_px = px
            self.peak_slot = slot
            self.low_px = px
            self.low_slot = slot
        elif px <= self.low_px or self.low_px == 0.0:
            self.low_px = px
            self.low_slot = slot
        self.recent.append((slot, px))

    def pullback(self):
        """Fraction below the peak, 0 when at/above it."""
        if self.peak_px <= 0 or self.last_px <= 0:
            return 0.0
        return max(0.0, 1.0 - self.last_px / self.peak_px)

    def bounce(self):
        """Fraction above the post-peak low."""
        if self.low_px <= 0 or self.last_px <= 0:
            return 0.0
        return max(0.0, self.last_px / self.low_px - 1.0)

    def fresh_buys(self, slot, within_slots=300):
        """Buy prints and buy share of volume in the recent tape."""
        buys = 0
        buy_sol = 0
        sell_sol = 0
        for at, is_buy, sol in self.buy_tape:
            if slot - at > within_slots:
                continue
            if is_buy:
                buys += 1
                buy_sol += sol
            else:
                sell_sol += sol
        total = buy_sol + sell_sol
        share = buy_sol / total if total else 0.0
        return buys, share, buy_sol

    def rising(self):
        """Last print above the print a few steps back: not still falling."""
        if len(self.recent) < 3:
            return False
        return self.recent[-1][1] >= self.recent[-3][1]


class Held:
    """Bookkeeping for one open (or just-ordered) position."""

    __slots__ = ("kind", "entry_slot", "entry_px", "best_gain", "quote")

    def __init__(self, kind, slot, px, quote):
        self.kind = kind
        self.entry_slot = slot
        self.entry_px = px
        self.best_gain = 0.0
        self.quote = quote


class Desk:
    """Strategy state folded batch by batch."""

    def __init__(self, hello):
        caps = hello.get("caps") or {}
        self.max_open = _int(caps.get("max_open_positions"), 5) or 5
        self.order_bps = _int(caps.get("max_order_bps_of_real_reserve"), 100)
        self.cash = _int((hello.get("capital") or {}).get("lamports"), 10 * LAMPORTS)
        self.coins = {}
        self.held = {}          # mint -> Held (ordered or filled)
        self.pending = {}       # client_id -> (side, mint)
        self.round_tripped = set()
        self.bought = set()
        self.cooldown = {}      # mint -> slot before which no re-entry
        self.entries = {}       # mint -> filled buys so far
        self.origin_slot = None
        self.seq = 0
        self.counter = 0

    # -- stream folding -------------------------------------------------

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    @staticmethod
    def price_of(virtual_quote, virtual_token):
        vq = _int(virtual_quote)
        vt = _int(virtual_token)
        if vq <= 0 or vt <= 0:
            return 0.0
        return vq / vt

    def fold(self, batch):
        slot = _int(batch.get("slot"))
        if self.origin_slot is None:
            self.origin_slot = slot
        for fill in batch.get("fills") or []:
            self.fold_fill(fill, slot)
        account = batch.get("account") or {}
        self.cash = _int(account.get("cash_lamports"), self.cash)
        live = {}
        for pos in account.get("positions") or []:
            tokens = _int(pos.get("token_amount"))
            if tokens > 0:
                live[pos.get("mint")] = (tokens, _int(pos.get("cost_lamports")))
        # Drop bookkeeping for positions the account no longer shows and
        # that have no order still in flight.
        in_flight = {mint for _side, mint in self.pending.values()}
        for mint in list(self.held):
            if mint not in live and mint not in in_flight:
                del self.held[mint]
        self.live = live
        for mark in batch.get("marks") or []:
            c = self.coin(mark.get("mint"), _int(mark.get("slot"), slot))
            c.observe(_int(mark.get("slot"), slot),
                      self.price_of(mark.get("virtual_quote_reserves"),
                                    mark.get("virtual_token_reserves")),
                      _int(mark.get("real_quote_reserves")))
        for event in batch.get("events") or []:
            self.fold_event(event, slot)
        return slot

    def fold_fill(self, fill, slot):
        cid = fill.get("client_id")
        sent = self.pending.pop(cid, None)
        mint = fill.get("mint")
        if fill.get("status") != "filled" or not mint:
            if sent and sent[0] == "buy" and mint in self.held:
                # A refused buy never became a position.
                if mint not in getattr(self, "live", {}):
                    del self.held[mint]
            return
        if fill.get("side") == "buy":
            quote = _int(fill.get("quote_lamports"))
            tokens = _int(fill.get("token_amount"))
            held = self.held.get(mint)
            if held is None:
                held = Held("probe", slot, 0.0, quote)
                self.held[mint] = held
            if tokens > 0 and quote > 0:
                held.entry_px = quote / tokens
            held.entry_slot = slot
            held.quote = quote
            if quote >= 10_000_000:
                self.bought.add(mint)
            self.entries[mint] = self.entries.get(mint, 0) + 1
        elif fill.get("side") == "sell":
            if mint in self.bought:
                self.round_tripped.add(mint)
            self.held.pop(mint, None)
            self.cooldown[mint] = slot + 750  # ~5 min before any re-entry

    def fold_event(self, event, batch_slot):
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            return
        slot = _int(event.get("slot"), batch_slot)
        c = self.coin(mint, slot)
        if kind == "CompleteEvent":
            c.complete = True
            return
        if kind == "CreateEvent":
            c.observe(slot,
                      self.price_of(event.get("virtual_quote_reserves"),
                                    event.get("virtual_token_reserves")),
                      0)
            user = event.get("user")
            if user:
                c.wallets.add(user)
            return
        if kind != "TradeEvent":
            return
        c.trades += 1
        user = event.get("user")
        if user:
            c.wallets.add(user)
        c.buy_tape.append((slot, bool(event.get("is_buy")),
                           _int(event.get("sol_amount"))))
        c.observe(slot,
                  self.price_of(event.get("virtual_quote_reserves"),
                                event.get("virtual_token_reserves")),
                  _int(event.get("real_quote_reserves")))

    # -- order helpers ----------------------------------------------------

    def next_id(self, tag):
        self.counter += 1
        return "%s%d" % (tag, self.counter)

    def size_cap(self, coin):
        return coin.real_quote * self.order_bps // 10_000

    def elapsed_hours(self, slot):
        if self.origin_slot is None:
            return 0.0
        return max(0, slot - self.origin_slot) * SLOT_SECONDS / 3600.0

    def distinct_so_far(self):
        return len(self.round_tripped | {m for m in self.held if m in self.bought})

    # -- exits --------------------------------------------------------------

    def exit_orders(self, slot):
        orders = []
        for mint in sorted(self.live):
            tokens, _cost = self.live[mint]
            held = self.held.get(mint)
            coin = self.coins.get(mint)
            if held is None or coin is None or coin.last_px <= 0:
                continue
            if any(m == mint for _s, m in self.pending.values()):
                continue
            entry = held.entry_px
            if entry <= 0 and tokens > 0 and _cost > 0:
                entry = _cost / tokens
                held.entry_px = entry
            if entry <= 0:
                continue
            gain = coin.last_px / entry - 1.0
            held.best_gain = max(held.best_gain, gain)
            age_sec = max(0, slot - held.entry_slot) * SLOT_SECONDS
            hours = self.elapsed_hours(slot)
            reason = None
            if held.kind == "main":
                if gain >= 0.30:
                    reason = "target"
                elif gain <= -0.08:
                    reason = "stop"
                elif held.best_gain >= 0.20 and gain <= held.best_gain - 0.12:
                    reason = "trail"
                elif age_sec >= 2400:
                    reason = "hard-time"
                elif age_sec >= 1500 and gain < 0.05:
                    # Widened fade window: a flat main position gets
                    # 25 minutes, not 15, before it is written off.
                    reason = "fade"
            else:
                if gain >= 0.45:
                    reason = "probe-target"
                elif gain <= -0.09:
                    reason = "probe-stop"
                elif held.best_gain >= 0.28 and gain <= held.best_gain - 0.15:
                    reason = "probe-trail"
                elif age_sec >= 1500:
                    reason = "probe-hard-time"
                elif age_sec >= 900 and gain < 0.08:
                    reason = "probe-fade"
            if (slot - coin.last_slot) * SLOT_SECONDS > 600 and age_sec > 600:
                # The tape has gone quiet: take whatever exit is left
                # rather than sit in a coin nobody trades any more.
                reason = "illiquid"
            if coin.complete:
                reason = "complete"
            if hours >= 5.8:
                reason = "close-out"
            if reason:
                cid = self.next_id("s")
                orders.append({
                    "side": "sell",
                    "client_id": cid,
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": 1500,
                })
                self.pending[cid] = ("sell", mint)
        return orders

    # -- entries --------------------------------------------------------------

    def main_candidate(self, coin, slot):
        """Score a wide-wallet pullback, or None when it is not buyable."""
        if len(coin.wallets) < MAIN_WALLETS or coin.complete:
            return None
        pull = coin.pullback()
        if pull < 0.16 or pull > 0.55:
            return None
        # Widened fade window on entry too: a peak up to ~30 minutes old
        # can still bounce; older than that the crowd has usually left.
        if (slot - coin.peak_slot) * SLOT_SECONDS > 1800:
            return None
        if (slot - coin.last_slot) * SLOT_SECONDS > 240:
            return None
        bounce = coin.bounce()
        if bounce < 0.04:
            return None
        buys, share, buy_sol = coin.fresh_buys(slot)
        # A wide wallet count earned hours ago means nothing if nobody
        # is actually buying the bounce now.
        if buys < 2 or share < 0.55 or buy_sol < 100_000_000:
            return None
        if not coin.rising():
            return None
        if self.entries.get(coin.mint, 0) >= 2:
            return None  # two main trips per coin; fees punish churn
        cap = self.size_cap(coin)
        quote = min(MAIN_QUOTE, cap * 92 // 100)
        if quote < MAIN_MIN_QUOTE:
            return None
        fresh = 0.05 if coin.mint not in self.round_tripped else 0.0
        score = pull + bounce + fresh + min(len(coin.wallets), 60) / 2000.0
        return score, quote

    def probe_candidate(self, coin, slot, relaxed):
        """Score a bounce-confirmed probe, or None."""
        wallets = len(coin.wallets)
        if wallets < (6 if relaxed else PROBE_WALLETS) or coin.complete:
            return None
        if coin.mint in self.round_tripped or coin.mint in self.bought:
            return None  # a probe only counts on a brand-new coin
        pull = coin.pullback()
        # Never steal a wide-wallet coin whose pullback is still
        # forming: it may become a main-book entry shortly.
        if wallets >= MAIN_WALLETS and 0.08 <= pull < 0.16:
            return None
        if pull < 0.12 or pull > 0.45:
            return None
        if (slot - coin.peak_slot) * SLOT_SECONDS > 1200:
            return None
        if (slot - coin.last_slot) * SLOT_SECONDS > 180:
            return None
        # Tighter than before: the bounce must be confirmed, not hoped
        # for, because probe fees punish every flat round trip.
        if coin.bounce() < 0.06:
            return None
        buys, share, buy_sol = coin.fresh_buys(slot)
        if buys < 2 or share < 0.60 or buy_sol < 50_000_000:
            return None
        if not coin.rising():
            return None
        cap = self.size_cap(coin)
        if cap < PROBE_QUOTE * 108 // 100:
            return None
        score = pull + coin.bounce() + min(wallets, 40) / 2000.0
        return score, PROBE_QUOTE

    def entry_orders(self, slot, already):
        orders = []
        hours = self.elapsed_hours(slot)
        if hours >= 5.5:
            return orders
        open_count = len(self.held)
        if open_count >= self.max_open:
            return orders
        # Cash already nets filled buys; reserve only for buys still
        # in flight so the same lamports are never promised twice.
        inflight = sum(self.held[m].quote for _cid, (side, m)
                       in self.pending.items()
                       if side == "buy" and m in self.held)
        budget = self.cash - inflight

        mains = []
        probes = []
        # Pace for the distinct-coin guardrail: roughly linear to the
        # goal by hour four, then no more probes are needed at all.
        distinct = self.distinct_so_far()
        pace_goal = DISTINCT_GOAL if hours >= 4.0 else int(
            DISTINCT_GOAL * hours / 4.0) + 2
        behind = distinct < pace_goal
        relaxed = behind and hours >= 1.5
        need_probe = distinct < DISTINCT_GOAL and hours < 4.5

        for mint in sorted(self.coins):
            coin = self.coins[mint]
            if mint in self.held or slot < self.cooldown.get(mint, 0):
                continue
            if any(m == mint for _s, m in self.pending.values()):
                continue
            got = self.main_candidate(coin, slot)
            if got:
                mains.append((-got[0], mint, got[1]))
                continue
            if need_probe:
                got = self.probe_candidate(coin, slot, relaxed)
                if got:
                    probes.append((-got[0], mint, got[1]))
        mains.sort()
        probes.sort()

        # Main book first: it is the one that has to carry the day.
        for _neg, mint, quote in mains:
            if open_count >= self.max_open or len(orders) + already >= MAX_ORDERS:
                break
            if quote + 200_000 > budget:
                continue
            orders.append(self.buy(mint, quote, "main", slot))
            open_count += 1
            budget -= quote + 200_000

        if need_probe:
            # Reserve a slot for a forming main candidate unless the
            # distinct pace is badly behind.
            reserve = 1 if (mains or self.forming_main(slot)) and not behind else 0
            for _neg, mint, quote in probes:
                if open_count >= self.max_open - reserve:
                    break
                if len(orders) + already >= MAX_ORDERS:
                    break
                if quote + 200_000 > budget:
                    continue
                orders.append(self.buy(mint, quote, "probe", slot))
                open_count += 1
                budget -= quote + 200_000
                if distinct + sum(1 for o in orders if o["client_id"].startswith("p")) >= DISTINCT_GOAL:
                    break
        return orders

    def forming_main(self, slot):
        """Any wide-wallet coin in an early pullback worth reserving for."""
        for coin in self.coins.values():
            if len(coin.wallets) < MAIN_WALLETS or coin.complete:
                continue
            if coin.mint in self.held:
                continue
            pull = coin.pullback()
            if 0.08 <= pull < 0.20 and (slot - coin.last_slot) * SLOT_SECONDS <= 240:
                return True
        return False

    def buy(self, mint, quote, kind, slot):
        coin = self.coins[mint]
        cid = self.next_id("m" if kind == "main" else "p")
        self.held[mint] = Held(kind, slot, coin.last_px, quote)
        self.pending[cid] = ("buy", mint)
        return {
            "side": "buy",
            "client_id": cid,
            "mint": mint,
            "quote_lamports": str(quote),
            "max_slippage_bps": 1000,
        }

    def decide(self, batch):
        slot = self.fold(batch)
        orders = self.exit_orders(slot)
        orders.extend(self.entry_orders(slot, len(orders)))
        return orders[:MAX_ORDERS]


def main():
    desk = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            desk = Desk(msg)
        elif kind == "batch":
            if desk is None:
                desk = Desk({})
            orders = desk.decide(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq", 0), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
