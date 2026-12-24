"""Reduce official L2 updates to causal one-second best quotes and five-level depth."""

import concurrent.futures as cf
import tarfile
import time
import numpy as np
from .v34_data import archive, UNIVERSE, DIR, START, END, DAY

try:
    from ujson import loads
except ImportError:
    from json import loads


def update(levels, changes):
    for row in changes:
        price, qty = float(row[0]), float(row[1])
        if not (0 < price < 1e12 and 0 <= qty < 1e15):
            raise ValueError("Invalid L2 update")
        if qty:
            levels[price] = qty
        else:
            levels.pop(price, None)


def snapshot(bids, asks):
    b = sorted(bids, reverse=True)[:5]
    a = sorted(asks)[:5]
    if len(b) < 5 or len(a) < 5 or b[0] >= a[0]:
        return None
    return b[0], a[0], bids[b[0]], asks[a[0]], sum(bids[k] for k in b), sum(asks[k] for k in a)


def sample(rows, inst, start, seconds=DAY):
    # Row j contains the last state strictly before start+j+1, never the next update.
    out = np.zeros((seconds, 7))
    cursor = 0
    prev = None
    bids, asks = {}, {}
    for row in rows:
        at = int(row["ts"])
        if (
            row["instId"] != inst
            or not start * 1000 <= at < (start + seconds) * 1000
            or (prev is not None and at < prev)
        ):
            raise ValueError("Inconsistent book time/symbol")
        step = at // 1000 - start
        if cursor < step:
            if prev is not None and (q := snapshot(bids, asks)):
                out[cursor:step] = (prev, *q)
            cursor = step
        if row["action"] == "snapshot":
            bids.clear()
            asks.clear()
        elif row["action"] != "update" or prev is None:
            raise ValueError("Missing initial snapshot")
        update(bids, row["bids"])
        update(asks, row["asks"])
        prev = at
    if prev is None:
        raise ValueError("Empty depth")
    if q := snapshot(bids, asks):
        out[cursor:] = (prev, *q)
    return out


def path(sym, t):
    return DIR / f"{sym}-{t}.npy"


def reduce_book(job):
    sym, t = job
    target = path(sym, t)
    if target.exists():
        return
    with tarfile.open(archive(sym, t, "book")[0], "r|gz", bufsize=262144) as tar:
        member = next(iter(tar))
        with tar.extractfile(member) as f:
            out = sample(map(loads, f), sym + "-USDT-SWAP", t)
        if tar.next() is not None:
            raise ValueError("Unexpected member")
    temp = target.with_suffix(".tmp")
    with temp.open("wb") as f:
        np.save(f, out, allow_pickle=False)
    temp.replace(target)
    print(sym, t, len(out), np.count_nonzero(out[:, 0]), flush=True)


def run():
    jobs = {(s, t) for s in UNIVERSE for t in range(START, END, DAY) if not path(s, t).exists()}
    deadline = time.monotonic() + 900
    with cf.ProcessPoolExecutor(max_workers=4) as pool:
        active = {}
        while jobs or active:
            for job in sorted(jobs, key=lambda x: -x[1]):
                if len(active) >= 4:
                    break
                if archive(*job, "book")[0].exists():
                    active[pool.submit(reduce_book, job)] = job
                    jobs.remove(job)
            if not active:
                if time.monotonic() > deadline:
                    break
                time.sleep(2)
                continue
            for task in cf.wait(active, return_when=cf.FIRST_COMPLETED).done:
                job = active.pop(task)
                try:
                    task.result()
                except Exception as exc:
                    print("failed", job, repr(exc), flush=True)
    print("missing", jobs)


if __name__ == "__main__":
    run()
