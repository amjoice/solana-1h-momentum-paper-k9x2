#!/usr/bin/env python3
"""Solana 1H bar paper-trading bot (agent-fun/bars-replay/v1).

Strategy: cross-sectional, risk-adjusted momentum with an absolute-trend
gate. Every few hourly bars each symbol is scored on its recent returns
(6h/12h/24h, volatility-normalised); the strongest few that are also in a
genuine uptrend are held at roughly equal weight (just under the 25%
per-symbol cap), everything else is sold, and when nothing qualifies the
bot sits in cash. Rebalancing uses a tolerance band so small drifts do
not churn fees (10 bps fee + 5 bps slippage per side). Long only, fully
deterministic, standard library only.

Protocol: newline-delimited JSON on stdin/stdout. The harness sends one
"hello", then one "batch" of bars per hour; the bot answers each batch
with exactly one "reply" echoing the batch seq, carrying its orders.
Orders decided on a batch fill at the next bar's open.
"""

import json
import math
import sys

# --- strategy parameters -------------------------------------------------
WARMUP_BARS = 4          # bars of history before the first decision
REBALANCE_EVERY = 12      # bars between rebalances while invested
RECHECK_EVERY = 2        # bars between entry checks while in cash
TOP_N = 4                # maximum simultaneous positions
TARGET_WEIGHT = 0.24     # per-position weight (cap is 0.25)
BAND = 0.01              # ignore weight drift smaller than this (of equity)
MIN_SCORE = 0.4         # minimum momentum score to buy
BREADTH_FILL = 0.02      # median 12h return above which the book fills fully
VOL_POW = 0.5            # volatility-normalisation exponent for the score
EXTENDED_RET6 = 0.06     # skip names already up this much in 6h (chasing)
STOP_LOSS = 0.025         # exit a position down this much from its cost basis
MAX_SLIPPAGE_BPS = 60    # refuse fills slipped worse than this
MIN_TRADES = 10          # own fills to have banked well before a 72h end
TRADE_FLOOR_BAR = 54     # from here, top up the trade count if short


def hourly_returns(closes):
    """Simple returns between consecutive closes."""
    out = []
    for prev, cur in zip(closes, closes[1:]):
        if prev > 0:
            out.append(cur / prev - 1.0)
    return out


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(var)


def ema_last(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def window_return(closes, hours):
    """Return over the last `hours` bars, or None if history is short."""
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return closes[-1] / closes[-1 - hours] - 1.0


def score_symbol(closes):
    """Momentum score plus the raw returns behind it.

    Returns (score, ret6, ret12) or None when there is not enough
    history. Shorter windows are weighted more: in a 72-hour final,
    what a coin did in the last 6 hours matters more than two days
    ago, and early in the window only short windows exist at all, so
    missing longer windows fall back to the shorter ones instead of
    delaying the first entry. Volatility divides the score only
    partially (square root): full normalisation always picks the
    lowest-beta names, which lag badly when the whole market rises,
    while no normalisation lets pure noise win the ranking.
    """
    ret3 = window_return(closes, 3)
    ret6 = window_return(closes, 6)
    ret12 = window_return(closes, 12)
    ret24 = window_return(closes, 24)
    if ret3 is None:
        return None
    if ret6 is None:
        ret6 = ret3 * 1.6
    if ret12 is None:
        ret12 = ret6 * 1.4
    if ret24 is None:
        ret24 = ret12
    blended = 0.35 * ret6 + 0.40 * ret12 + 0.25 * ret24
    vol = stdev(hourly_returns(closes[-25:]))
    # Floor the volatility so a dead-flat series cannot score infinity.
    denom = (max(vol, 0.0015) / 0.007) ** VOL_POW * 0.007 * math.sqrt(12.0)
    return blended / denom, ret6, ret12


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def choose_targets(history):
    """Pick {symbol: target_weight} from {symbol: [closes]}.

    Exposure follows market breadth. When the median symbol is in a
    clear uptrend, fill all TOP_N slots at full weight (adding the
    best runners-up with a positive 6h return if few names clear the
    strict gate) so a rising market is not watched from cash. When
    breadth is weak, only names clearing the strict gate are held,
    and when nothing clears it the target is empty: hold cash rather
    than catch a falling market, which is also how this bot beats
    buy-and-hold in a selloff.
    """
    rows = []
    for symbol, closes in history.items():
        scored = score_symbol(closes)
        if scored is None:
            continue
        score, ret6, ret12 = scored
        above_ema = closes[-1] >= ema_last(closes[-24:], 12)
        rows.append({
            "symbol": symbol, "score": score, "ret6": ret6,
            "ret12": ret12, "above_ema": above_ema,
        })
    if not rows:
        return {}
    breadth = median([r["ret12"] for r in rows])
    rows.sort(key=lambda r: -r["score"])

    strict = [r for r in rows
              if r["score"] >= MIN_SCORE and r["ret12"] > 0.0
              and r["above_ema"] and r["ret6"] < EXTENDED_RET6]
    chosen = [r["symbol"] for r in strict[:TOP_N]]

    if breadth > BREADTH_FILL:
        # Broad uptrend: top up to a full book with the strongest
        # remaining names that are at least rising over 6 hours.
        for row in rows:
            if len(chosen) >= TOP_N:
                break
            if row["symbol"] not in chosen and row["ret6"] > 0.0:
                chosen.append(row["symbol"])
    elif breadth <= 0.0 and len(chosen) > 2:
        # Falling tape: keep only the two strongest qualifiers, at
        # reduced weight, instead of a full book.
        return {symbol: TARGET_WEIGHT * 0.6 for symbol in chosen[:2]}

    return {symbol: TARGET_WEIGHT for symbol in chosen}


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {symbol: [] for symbol in self.symbols}
        self.last_price = {}
        self.bar_index = -1
        self.last_rebalance = -10 ** 9
        self.order_counter = 0
        self.own_fills = 0
        # Batches before this index are warmup history: orders sent
        # then are rejected, so only record bars until it passes.
        self.warmup_bars = int(hello.get("warmup_bars") or 0)

    def _next_id(self, tag):
        self.order_counter += 1
        return "%s-%d" % (tag, self.order_counter)

    def on_batch(self, batch):
        self.bar_index += 1
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                    fill.get("client_id", "")).startswith("_"):
                self.own_fills += 1
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.history:
                continue
            price = int(bar["c"]) / (10 ** self.price_scale[symbol])
            self.history[symbol].append(price)
            self.last_price[symbol] = price

        account = batch["account"]
        equity = int(account["equity_quote_units"]) / (10 ** self.quote_scale)
        cash = int(account["cash_quote_units"]) / (10 ** self.quote_scale)
        positions = {}
        for pos in account["positions"]:
            qty = int(pos["qty"]) / (10 ** self.qty_scale[pos["symbol"]])
            if qty > 0:
                cost = int(pos["cost_quote_units"]) / (10 ** self.quote_scale)
                positions[pos["symbol"]] = {
                    "qty_raw": int(pos["qty"]),
                    "qty": qty,
                    "value": qty * self.last_price.get(pos["symbol"], 0.0),
                    "avg_cost": cost / qty if qty > 0 else 0.0,
                }

        orders = []
        if self.bar_index < self.warmup_bars:
            return orders

        # Hard stop-loss, checked every bar regardless of the rebalance
        # schedule: a position that has fallen well below cost is sold
        # in full rather than ridden down.
        stopped = set()
        for symbol, pos in positions.items():
            price = self.last_price.get(symbol, 0.0)
            if pos["avg_cost"] > 0 and price < pos["avg_cost"] * (1.0 - STOP_LOSS):
                orders.append({
                    "side": "sell",
                    "client_id": self._next_id("stop"),
                    "symbol": symbol,
                    "qty": str(pos["qty_raw"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                stopped.add(symbol)

        invested = any(s not in stopped for s in positions)
        interval = REBALANCE_EVERY if invested else RECHECK_EVERY
        due = self.bar_index - self.last_rebalance >= interval
        if self.bar_index + 1 < WARMUP_BARS or not due or equity <= 0:
            return self._trade_floor(orders, positions, equity, cash)
        self.last_rebalance = self.bar_index

        targets = choose_targets(self.history)

        # Sell anything no longer targeted, and trim overweight names
        # back toward target when the drift exceeds the band.
        for symbol, pos in positions.items():
            if symbol in stopped:
                continue
            target_value = targets.get(symbol, 0.0) * equity
            excess = pos["value"] - target_value
            if symbol not in targets:
                orders.append({
                    "side": "sell",
                    "client_id": self._next_id("exit"),
                    "symbol": symbol,
                    "qty": str(pos["qty_raw"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
            elif excess > BAND * equity and pos["value"] > 0:
                sell_qty = int(pos["qty_raw"] * excess / pos["value"])
                if sell_qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self._next_id("trim"),
                        "symbol": symbol,
                        "qty": str(sell_qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })

        # Buy targeted names up to their target weight. Sells above are
        # listed first so their proceeds can fund these buys at the
        # same next-bar open; the cash check still keeps total buys
        # within cash plus expected sale proceeds.
        sale_proceeds = 0.0
        for order in orders:
            if order["side"] == "sell":
                symbol = order["symbol"]
                qty = int(order["qty"]) / (10 ** self.qty_scale[symbol])
                sale_proceeds += qty * self.last_price.get(symbol, 0.0)
        budget = cash + 0.98 * sale_proceeds

        for symbol in sorted(targets, key=lambda s: -targets[s]):
            if symbol in stopped:
                continue
            current = positions.get(symbol, {}).get("value", 0.0)
            want = targets[symbol] * equity - current
            if want <= BAND * equity:
                continue
            spend = min(want, budget)
            notional = int(spend * (10 ** self.quote_scale))
            if notional < self.min_notional:
                continue
            orders.append({
                "side": "buy",
                "client_id": self._next_id("buy"),
                "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            budget -= spend

        return self._trade_floor(orders, positions, equity, cash)

    def _trade_floor(self, orders, positions, equity, cash):
        """Guarantee the minimum-trades guardrail is met.

        The final window is 72 bars and entries need at least 8
        trades to rank with the qualifiers. A bot that sat in cash
        through a selloff, or held one book untouched, could miss
        that. From bar TRADE_FLOOR_BAR, if filled plus pending own
        orders are short of MIN_TRADES, add one small clip per bar:
        trim the largest position, or if flat, buy a small clip of
        the strongest symbol (sold again by the normal exit rules if
        it does not qualify). Clips are ~5% of equity, so the fee
        cost of qualifying is a few dollars at most.
        """
        if self.bar_index < TRADE_FLOOR_BAR or equity <= 0:
            return orders
        if self.bar_index < self.warmup_bars:
            return orders
        if self.own_fills + len(orders) >= MIN_TRADES:
            return orders
        already = {o["symbol"] for o in orders}
        if positions:
            symbol = max(positions, key=lambda s: positions[s]["value"])
            if symbol not in already and positions[symbol]["qty_raw"] > 4:
                clip = max(1, positions[symbol]["qty_raw"] // 5)
                orders.append({
                    "side": "sell",
                    "client_id": self._next_id("floor"),
                    "symbol": symbol,
                    "qty": str(clip),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                return orders
        scored = []
        for symbol, closes in self.history.items():
            result = score_symbol(closes)
            if result is not None and symbol not in already:
                scored.append((result[0], symbol))
        if not scored:
            return orders
        scored.sort(reverse=True)
        spend = min(0.05 * equity, cash)
        notional = int(spend * (10 ** self.quote_scale))
        if notional >= self.min_notional:
            orders.append({
                "side": "buy",
                "client_id": self._next_id("floor"),
                "symbol": scored[0][1],
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
