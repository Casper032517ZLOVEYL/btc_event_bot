"""V12 public archive acquisition, independent of evaluation and wallet state."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from hashlib import sha256
from pathlib import Path
from .v11_data import COINS, DAY, TAIL, ROOT, OUT, read, load, collect_one, reduced
from .v3_history import download, request, calendar, store

PLAN = "c3aded7e4c72cba47b1fda16addf3f98c6e42eb02fab303e23c6b426cc8fdadc"
JAN = 1767225600
STOP = TAIL + 16 * 3600
CACHE = ROOT / "v12"


def verify():
    if sha256(Path(__file__).with_name("OKX_V12_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("V12 plan changed")


def bars(sym, early):
    folder = CACHE / ("january" if early else "december")
    folder.mkdir(exist_ok=True, parents=True)
    right, n = (JAN + 42 * DAY, 48) if early else (TAIL + DAY, 7)
    download(sym + "-USDT-SWAP", folder, right, n)
    series = read(folder, sym)
    if [x[0] for x in series] != list(range(right - n * DAY, right, 300)):
        raise ValueError(("incomplete", sym, len(series)))
    if not early:
        _, f = calendar(sym + "-USDT-SWAP", STOP, 1)
        if not all(t in f for t in range(TAIL, STOP + 1, 28800)):
            raise ValueError(sym)
        store(folder / (sym + "-funding.json"), f)
        load(sym, TAIL, STOP, True)
    return sym, early


def prepare():
    verify()
    CACHE.mkdir(exist_ok=True, parents=True)
    OUT.mkdir(exist_ok=True, parents=True)
    instruments = request("public/instruments?instType=SWAP")
    specs = {
        s: {k: float(r[k]) for k in ("tickSz", "lotSz", "minSz", "ctVal")}
        for s in COINS
        for r in instruments
        if r["instId"] == s + "-USDT-SWAP"
        and r["state"] == "live"
        and r["ctType"] == "linear"
        and r["settleCcy"] == "USDT"
    }
    if set(specs) != set(COINS):
        raise ValueError("instrument metadata")
    store(CACHE / "specs.json", specs)
    errors = []
    with ProcessPoolExecutor(4) as pool, ThreadPoolExecutor(4) as threads:
        jobs = {
            pool.submit(collect_one, (s, TAIL, k)): (s, k)
            for s in COINS
            for k in ("book", "trade")
            if not reduced(s, TAIL, k).exists()
        }
        jobs.update(
            {threads.submit(bars, s, early): (s, early) for early in [False, True] for s in COINS}
        )
        for f in as_completed(jobs):
            if f.exception():
                errors.append((jobs[f], str(f.exception())))
                print("ERROR", errors[-1], flush=True)
            else:
                print("done", jobs[f], flush=True)
    if errors:
        raise ValueError(errors)


if __name__ == "__main__":
    prepare()
