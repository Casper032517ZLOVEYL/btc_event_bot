"""OKX public five-level book and taker confirmation. Paper-only."""

from collections import deque
from .okx_swaps import SwapMonitor, SYMBOLS
from .v34_policy import signal, confirm


def depth(row):
    sides = []
    for key, d in (("bids", -1), ("asks", 1)):
        levels = [(float(x[0]), float(x[1])) for x in row[key][:5]]
        if (
            len(levels) != 5
            or any(not 0 < p < 1e12 or not 0 < v < 1e15 for p, v in levels)
            or any((b[0] - a[0]) * d <= 0 for a, b in zip(levels, levels[1:]))
        ):
            raise ValueError("depth")
        sides.append((*levels[0], sum(x[1] for x in levels)))
    (bid, bq, bd), (ask, aq, ad) = sides
    if ask <= bid:
        raise ValueError("Crossed depth")
    return (int(row["ts"]), bid, ask, bq, aq, bd, ad)


class FlowMonitor(SwapMonitor):
    def __init__(self):
        super().__init__(v3=True, signal_factory=signal, market_context=True)
        self.books = {}
        self.volumes = {}
        self.last_id = {}
        self.decisions = {}

    def disconnected(self):
        self.books.clear()
        self.volumes.clear()
        self.last_id.clear()
        self.decisions.clear()

    def book(self, inst, row, now):
        if inst not in SYMBOLS:
            return
        snap = depth(row)
        if not 0 <= now - snap[0] / 1000 < 5:
            return
        with self.lock:
            history = self.books.setdefault(inst, deque(maxlen=65))
            if history and snap[0] < history[-1][0]:
                return
            if history and snap[0] // 1000 == history[-1][0] // 1000:
                history.pop()
            history.append(snap)

    def trade(self, row, now):
        inst = row["instId"]
        ts = int(row["ts"])
        tid = int(row["tradeId"])
        size = float(row["sz"])
        if (
            inst not in SYMBOLS
            or not 0 <= now - ts / 1000 < 30
            or not 0 < size < 1e14
            or row["side"] not in ("buy", "sell")
        ):
            return
        with self.lock:
            if tid <= self.last_id.get(inst, -1):
                return
            self.last_id[inst] = tid
            vol = self.volumes.setdefault(inst, deque(maxlen=65))
            sec = ts // 1000
            if vol and vol[-1][0] > sec:
                return
            if not vol or vol[-1][0] != sec:
                vol.append([sec, 0.0, 0.0])
            vol[-1][1 if row["side"] == "buy" else 2] += size
        super().trade(row, now)

    def decision(self, inst, s, now):
        cut = s.at + 10
        if not cut <= now < cut + 4 or self.warm.get(inst, now) > cut - 30:
            return None
        if self.decisions.get(inst, (None,))[0] != cut:
            if now >= cut + 1:
                return None
            history = self.books.get(inst, ())
            snaps = [
                next((r for r in reversed(history) if r[0] < i * 1000), None)
                for i in range(cut - 4, cut + 1)
            ]
            vols = [v for v in self.volumes.get(inst, ()) if cut - 30 <= v[0] < cut]
            choice = None
            if all(snaps) and vols:
                choice = confirm(s, snaps, sum(v[1] for v in vols), sum(v[2] for v in vols))
            self.decisions[inst] = (cut, choice, now)
        _, choice, observed = self.decisions[inst]
        return choice if now >= cut + 1 and self.quotes.get(inst, {}).get("at", 0) > observed else None
