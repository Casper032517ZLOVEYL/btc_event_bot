"""Request only public 1m candle pages surrounding confirmed pullbacks."""

import json
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from math import isfinite
from .v3_history import ROOT, SYMBOLS, request, store, fetch
from .v3_policy import entry_filter, size_for
from .swap_paper import CAPITAL
from .v32_policy import signal, limit

LAST = 1797638400
DAY = 86400
BATCHES = ((LAST, 28), (LAST - 28 * DAY, 28), (LAST - 56 * DAY, 28), (LAST - 84 * DAY, 9))
CACHE = ROOT / "v32-minutes"


def read(folder, name):
    return json.loads((folder / (name + ".json")).read_text())


def setups(end, days):
    folder = ROOT / f"bars-{end}-{days}"
    specs = read(folder, "specs")
    funding = read(folder, "funding")
    for sym in SYMBOLS.values():
        bars = read(folder, sym)
        times = set(map(int, funding[sym]))
        stop = end
        if end == LAST:
            extra = ROOT / f"bars-{end+57600}-1"
            bars.extend(b for b in read(extra, sym) if b[0] >= end)
            times.update(map(int, read(extra, "funding")[sym]))
            stop += 57600
        start = end - days * DAY
        if len(bars) != (stop - start) // 300 or any(b[0] != start + 300 * i for i, b in enumerate(bars)):
            raise ValueError("Invalid time grid for " + sym)
        if not set(range(start, stop + 1, 28800)) <= times or any(
            t % 28800 for t in times if start <= t <= stop
        ):
            raise ValueError("Funding calendar incomplete for " + sym)
        spec = specs[sym]
        tick = spec["tickSz"]
        for i in range(144, len(bars) - 5):
            s = signal(sym, bars[i - 144 : i], tick)
            if s is None:
                continue
            px = limit(s, tick)
            if entry_filter(s, px, (s.at // 28800 + 1) * 28800) and size_for(
                s, px, spec, CAPITAL, CAPITAL, s.features[-1]
            ):
                yield s, spec, bars[i : i + 6]


def page(sym, stop):
    f = CACHE / f"{sym}-{stop}.json"
    if f.exists():
        return
    rows = request(f"market/history-candles?instId={sym}-USDT-SWAP&bar=1m&limit=300&after={stop*1000}")
    data = {}
    for r in rows:
        t = int(r[0]) // 1000
        if t >= stop or r[8] != "1":
            continue
        o, h, l, c, v = map(float, r[1:6])
        if not (
            0 < l <= min(o, c) <= max(o, c) <= h
            and v >= 0
            and all(map(isfinite, (o, h, l, c, v)))
            and t % 60 == 0
        ):
            raise ValueError((sym, t))
        data[t] = [t, o, h, l, c, v]
    if not data:
        raise ValueError("Empty page")
    store(f, data)


def collect(end, days):
    CACHE.mkdir(exist_ok=True)
    groups = defaultdict(list)
    for s, _, _ in setups(end, days):
        groups[s.symbol].append(s.at)
    jobs = []
    for sym, ats in groups.items():
        start = end + DAY
        for t in reversed(ats):
            if t < start:
                jobs.append((sym, t + 1800))
                start = t - 270 * 60
    print(end, sum(map(len, groups.values())), "candidates", len(jobs), "pages", flush=True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(page, *job) for job in jobs]
        for i, future in enumerate(futures):
            future.result()
            if (i + 1) % 50 == 0:
                print(end, i + 1, flush=True)
    print("complete", end, flush=True)


if __name__ == "__main__":
    for batch in BATCHES:
        fetch(*batch)
        if batch[0] == LAST:
            fetch(LAST + 57600, 1)
        collect(*batch)
