"""Exact prefilter for a fixed hourly rule. No price is inferred from candles."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, FIRST_COMPLETED, wait
from collections import defaultdict
from pathlib import Path
import hashlib
import fcntl
import subprocess
import time
import numpy as np
from .v9_policy import Clock
from .v8_gate import FIRST
from .v34_data import DAY, END, DIR
from .v32_data import BATCHES, ROOT, read, LAST
from .okx_swaps import COINS
from .v4_collect import collect_one, reduced
from .v4_marks import CACHE, load
from .v7_history import rates
from .v3_history import store

START = FIRST - 42 * DAY
TAIL = END + 4 * DAY
PLAN = "5dc593d9671d3ad503138b502ce6cd848d2c9c397d66a8143b6d06aec38705b6"
OUT = Path(__file__).resolve().parents[1] / "output"


def verify():
    if hashlib.sha256(Path(__file__).with_name("OKX_V11_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Study plan mismatch")


def histories(a, b):
    folders = [ROOT / f"bars-{t}-{n}" for t, n in reversed(BATCHES) if t > a - 6 * DAY and t - n * DAY < b]
    if a >= END:
        folders = [ROOT / f"bars-{TAIL}-10"]
    specs = read(ROOT / f"bars-{LAST}-28", "specs")
    data = {}
    for s in COINS:
        if any(read(f, "specs")[s] != specs[s] for f in folders):
            raise ValueError("Specs changed " + s)
        rows = [r for f in folders for r in read(f, s) if a - 6 * DAY <= r[0] < b]
        if [r[0] for r in rows] != list(range(a - 6 * DAY, b, 300)):
            raise ValueError("Missing bars " + s)
        funding = rates(s) if a < END else {int(t): v for t, v in read(folders[0], "funding")[s].items()}
        if {t for t, v in funding.items() if a <= t <= b and np.isfinite(v)} != set(range(a, b + 1, 28800)):
            raise ValueError("Settlement clock " + s)
        data[s] = rows
    return data, specs


def setups(a, b):
    data, specs = histories(a, b)
    clock = Clock(60, data)
    found = defaultdict(list)
    for t in range(a, b, 3600):
        if t == FIRST:  # initial V9 replay lacked the preceding second-level observation
            continue
        i = (t - a + 6 * DAY) // 300
        peers = {s: x[i - 49 : i] for s, x in data.items()}
        for sym in COINS:
            ctx = clock.context(
                sym, data[sym][i - 144 : i], specs[sym]["tickSz"], peers, data["BTC"][i - 13 : i]
            )
            if ctx and ctx[0].features[0] == 1:
                found[sym, t // DAY * DAY].append(ctx)
    return data, specs, found


def trade_jobs(ctx):
    return {
        (s, t // DAY * DAY, "trade")
        for (s, _), rows in ctx.items()
        for signal, _, _ in rows
        for t in (signal.at + 28800 - 20, signal.at + 28800 + 12)
    }


def volume(s, at, data):
    # trade files start at 16:00 UTC. Check both adjacent closed five-minute bins.
    pieces = []
    for t in (at - 300, at):
        day = (t + 28800) // DAY * DAY
        file = reduced(s, day, "trade")
        arr = np.load(file, mmap_mode="r", allow_pickle=False)
        j = t - day + 28800
        block = arr[j : j + 300]
        if arr.shape != (DAY, 2) or not np.isfinite(block).all() or np.any(block < 0):
            raise ValueError(file)
        i = (t - data[s][0][0]) // 300
        if data[s][i][0] != t or not np.isclose(block.sum(), data[s][i][5], atol=1e-5, rtol=1e-9):
            raise ValueError(f"Trade volume mismatch {s} {t}")
        pieces.append(block)
    return np.concatenate(pieces)[280:313]


def possible(ctx, vol):
    s = ctx[0]
    buy, sell = vol[:30].sum(axis=0)
    return s.side * (buy - sell) > 0 and (buy + sell) * 10 / s.features[8] >= 0.25


def needed(ctx):
    s = ctx[0]
    return {(s.symbol, t // DAY * DAY, "book") for t in (s.at - 51, s.at)}


def progress(books, state):
    done = sum(reduced(*j).exists() for j in books)
    files = [CACHE / f"{sym}-{t}.json" for sym in COINS for t in range(FIRST, START, -30000)]
    store(
        OUT / "OKX-V11-progress.json",
        dict(
            start=START,
            end=FIRST,
            symbols=len(COINS),
            book_days=done,
            total=len(books),
            marks=sum(f.exists() for f in files),
            pages=len(files),
            issues=[],
            status=state,
            updated=int(time.time()),
        ),
    )


def prepare():
    verify()
    OUT.mkdir(exist_ok=True)
    with (DIR / ".v11.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        tasks = [setups(a, b) for a, b in ((START, FIRST), (TAIL - 28800, TAIL))]
        flows = set().union(*(trade_jobs(x[2]) for x in tasks))
        books = set()
        with ProcessPoolExecutor(4) as pool, ThreadPoolExecutor(2) as m:
            for _ in pool.map(
                collect_one,
                [job for job in flows | {(s, TAIL, "trade") for s in COINS} if not reduced(*job).exists()],
            ):
                pass
            for data, specs, ctx in tasks:
                for (sym, _), rows in ctx.items():
                    for item in rows:
                        if possible(item, volume(sym, item[0].at, data)):
                            books.update(needed(item))
            for attempt in range(1, 25):
                progress(books, "fetching")
                remaining = [j for j in sorted(books, key=lambda j: -j[1]) if not reduced(*j).exists()]
                print("attempt", attempt, "pending", len(remaining), flush=True)
                # Keep downloads off a broken connection and leave capacity for the live feed.
                ping = subprocess.run(
                    ["curl", "-q", "-fsS", "--max-time", "10", "https://www.okx.com/api/v5/public/time"],
                    stdout=subprocess.DEVNULL,
                )
                if ping.returncode == 0:
                    jobs = {m.submit(load, s, START, FIRST, True): s for s in COINS}
                    jobs.update({pool.submit(collect_one, j): j for j in remaining})
                    failed = []
                    while jobs:
                        done, _ = wait(jobs, timeout=20, return_when=FIRST_COMPLETED)
                        for f in done:
                            name = jobs.pop(f)
                            if f.exception():
                                failed.append(name)
                                print(name, f.exception(), flush=True)
                        progress(books, "fetching")
                    if not failed:
                        if any(not reduced(*j).exists() for j in books | flows):
                            raise RuntimeError("Incomplete archive")
                        store(
                            OUT / "OKX-V11-data.json",
                            dict(plan=PLAN, books=sorted(books), flows=sorted(flows)),
                        )
                        progress(books, "verifying")
                        return
                progress(books, "retry")
                time.sleep(min(attempt * 15, 120))
            progress(books, "paused")
            raise RuntimeError("Retry budget exhausted")


if __name__ == "__main__":
    prepare()
    from .v11_replay import run

    run()
