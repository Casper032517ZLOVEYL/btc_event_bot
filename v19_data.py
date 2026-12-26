"""Public-only OKX acquisition for one fixed holdout. No PnL or wallet access."""

import json
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from math import isfinite
from pathlib import Path
from . import v3_history as history, v16_data as old, v16_events, v11_replay, v13_marks
from .v16_data import d, COINS, DAY, p, digest
from .v4_replay import Event

START = d.TAIL + 28800
END = START + 4 * DAY
TEST = (START, END)
CACHE = d.ROOT / "v19"
PLAN = "31fb7c05409affe63dcde4e19de489bb6ea0785a8512ff13f1f260d7f6d86029"
RULE = "e7b99a7d72cd0415b7b39dd21b5e832d95937af3354bc06a2ca8297b80e81100"


def verify():
    for name, expected in (("OKX_V19_PLAN.md", PLAN), ("v19_policy.py", RULE)):
        if digest(Path(__file__).with_name(name)) != expected:
            raise ValueError("Changed V19 registration")
    if TEST != (1797840000, 1798185600):
        raise ValueError("Changed V19 interval")


def acquire(sym):
    inst = sym + "-USDT-SWAP"
    history.download(inst, CACHE, END, 10)
    path = CACHE / (sym + "-funding.json")
    if not path.exists():
        history.store(path, history.calendar(inst, END, 4)[1])


def panel(download):
    verify()
    if download:
        CACHE.mkdir(exist_ok=True)
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(acquire, COINS))
    bars = {}
    for sym in COINS:
        bars[sym] = d.read(CACHE, sym)
        if [x[0] for x in bars[sym]] != list(range(START - 6 * DAY, END, 300)):
            raise ValueError("Incomplete 5m series " + sym)
        rates = d.read(CACHE, sym + "-funding")
        cal = sorted(int(k) for k, v in rates.items() if START <= int(k) <= END and isfinite(v))
        if cal != list(range(START, END + 1, 28800)):
            raise ValueError("Invalid funding calendar " + sym)
    specs = d.read(d.ROOT / f"bars-{d.LAST}-28", "specs")
    clock = d.Clock(60, bars)
    groups, meta = {}, {}
    for t in range(START, END, 900):
        i = (t - START + 6 * DAY) // 300
        peers = {s: x[i - 49 : i] for s, x in bars.items()}
        for sym in COINS:
            h = bars[sym][i - 144 : i]
            args = sym, h, specs[sym]["tickSz"], peers, bars["BTC"][i - 13 : i]
            ctrl = clock.context(*args) if t % 3600 == 0 else None
            if ctrl and (ctrl[0].features[0] != 1 or ctrl[0].side != -1):
                ctrl = None
            new = p.context(clock, *args)
            if ctrl or new:
                groups.setdefault((sym, t // DAY * DAY), []).append(new or ctrl)
                meta[sym, t] = ctrl, new, p.room(h) if new else None
    return bars, specs, groups, meta


def collect(jobs):
    missing = [j for j in sorted(jobs) if not d.reduced(*j).exists()]
    print("Missing", len(missing), "of", len(jobs), flush=True)
    if missing:
        with ProcessPoolExecutor(7) as pool:
            todo = {pool.submit(d.collect_one, j): j for j in missing}
            errors = []
            for f in as_completed(todo):
                if f.exception():
                    errors.append((todo[f], str(f.exception())))
            if errors:
                raise RuntimeError(errors)


def prepare(download=False):
    bars, specs, groups, meta = panel(download)
    flows = d.trade_jobs(groups)
    if download:
        collect(flows)
    matched = old.verify_volumes(bars, flows, START, END)
    valid = sorted(old.eligible(bars, groups), key=lambda x: (x[0].at, x[0].symbol))
    books = set().union(*(d.needed(ctx) for ctx in valid))
    if download:
        history.store(CACHE / "books.json", sorted(books))
        with ThreadPoolExecutor(3) as pool:
            marks = [pool.submit(v13_marks.marks, x[0].symbol, x[0].at, True) for x in valid]
            collect(books)
            for f in marks:
                f.result()
    stats = dict(
        setups=len(meta), books=len(books), flows=len(flows), volume_bins=matched, eligible=len(valid)
    )
    paths = {d.reduced(*job) for job in books | flows}
    paths.update(CACHE / (s + end) for s in COINS for end in (".json", "-funding.json"))
    paths.update(d.CACHE / f"{x[0].symbol}-{x[0].at+14700}.json" for x in valid)
    stats["files"] = {f.name: digest(f) for f in sorted(paths)}
    return bars, specs, meta, valid, stats


def build():
    bars, specs, meta, valid, stats = prepare()
    rows = {"v11": [], "raw": []}
    ratios = {}
    for ctx in valid:
        sym, t = ctx[0].symbol, ctx[0].at
        calendar = (t // 28800 + 1) * 28800
        if calendar <= t + 1860:
            continue
        book = v11_replay.quotes(sym, t, min(t + 14400, calendar - 60))
        if book is None:
            raise ValueError(("Stale depth", sym, t))
        vol = d.volume(sym, t, bars)
        control, rebound, room = meta[sym, t]
        for key, setup in (("v11", control), ("raw", rebound)):
            hit = v16_events.confirm(setup, book[:64], vol, specs[sym]) if setup else None
            if hit:
                s, lag = hit
                q = book[51:]
                rows[key].append(Event(s, specs[sym], q, lag, {}, v13_marks.marks(sym, t), calendar))
                if key == "raw":
                    ratios[sym, t] = p.ratio(s, room, specs[sym]["tickSz"], q[lag - 1], t + lag)
    return rows, ratios, stats


if __name__ == "__main__":
    print({k: v for k, v in prepare(True)[-1].items() if k != "files"})
