"""Collect the missing public archives for V11 shorts only."""

from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
from pathlib import Path
from . import v11_data as d, v7_history
from .v11_data import DAY, OUT, COINS

PLAN = "83f4e5abc987b5070a448cf039b100390f44e99c2b8322f0df56b5fb42684f73"
START = d.START - 42 * DAY
END = d.START
MANIFEST = OUT / "OKX-V13-data.json"


def verify():
    d.verify()
    if hashlib.sha256(Path(__file__).with_name("OKX_V13_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Experiment changed")


def inputs():
    verify()
    data = {s: [x for x in v7_history.history(s, START - 6 * DAY) if x[0] < END] for s in COINS}
    specs = d.read(d.ROOT / f"bars-{d.LAST}-28", "specs")
    clock = d.Clock(60, data)
    groups = {}
    for t in range(START, END, 3600):
        i = (t - START + 6 * DAY) // 300
        peers = {s: x[i - 49 : i] for s, x in data.items()}
        for s in COINS:
            ctx = clock.context(
                s, data[s][i - 144 : i], specs[s]["tickSz"], peers, data["BTC"][i - 13 : i]
            )
            if ctx and ctx[0].features[0] == 1 and ctx[0].side == -1:
                groups.setdefault((s, t // DAY * DAY), []).append(ctx)
    return data, specs, groups


def collect(tasks, pool):
    pending = [j for j in sorted(tasks) if not d.reduced(*j).exists()]
    print("needed", len(tasks), "missing", len(pending), flush=True)
    failed = []
    jobs = {pool.submit(d.collect_one, j): j for j in pending}
    for n, f in enumerate(as_completed(jobs), 1):
        if f.exception():
            print("error", jobs[f], str(f.exception()), flush=True)
            failed.append(jobs[f])
        if n % 5 == 0:
            print("complete", n, len(jobs), flush=True)
    if failed:
        raise RuntimeError(failed)


def eligible(data, groups):
    return [
        ctx
        for (s, _), items in groups.items()
        for ctx in items
        if d.possible(ctx, d.volume(s, ctx[0].at, data))
    ]


def prepare():
    data, _, groups = inputs()
    flows = d.trade_jobs(groups)
    print("short shapes", sum(map(len, groups.values())), flush=True)
    with ProcessPoolExecutor(8) as pool:
        collect(flows, pool)
        items = eligible(data, groups)
        books = set().union(*(d.needed(ctx) for ctx in items))
        print("pressure", len(items), flush=True)
        d.store(MANIFEST, dict(plan=PLAN, flows=sorted(flows), books=sorted(books), ready=False))
        collect(books, pool)
        if any(not d.reduced(*j).exists() for j in books | flows):
            raise ValueError("Missing files")
        d.store(MANIFEST, dict(plan=PLAN, flows=sorted(flows), books=sorted(books), ready=True))


if __name__ == "__main__":
    prepare()
