"""Validate daily UTC+8 trade files and aggregate taker contracts in half-open seconds."""

from concurrent.futures import ProcessPoolExecutor
import zipfile, csv, io
import numpy as np
from .v34_data import START, END, DIR, DAY, UNIVERSE, archive


def path(sym, t):
    return DIR / f"flow-{sym}-{t}.npy"


def reduce_flow(job):
    sym, t = job
    file = path(sym, t)
    if file.exists():
        return
    out = np.zeros((DAY, 2))
    prev = -1
    prior = None
    with zipfile.ZipFile(archive(sym, t, "trade")[0]) as z:
        (name,) = z.namelist()
        with z.open(name) as raw:
            reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig"))
            if next(reader)[:6] != ["instrument_name", "trade_id", "side", "price", "size", "created_time"]:
                raise ValueError("columns")
            for inst, tid, side, px, sz, ts, *rest in reader:
                at = int(ts)
                i = at // 1000 - (t - 28800)
                size = float(sz)
                if (
                    inst != sym + "-USDT-SWAP"
                    or not 0 <= i < DAY
                    or side not in ("buy", "sell")
                    or not 0 < size < 1e14
                    or not 0 < float(px) < 1e12
                    or at < prev
                    or (prior is not None and int(tid) <= prior)
                ):
                    raise ValueError((inst, tid, prior, ts, prev, i))
                out[i, 0 if side == "buy" else 1] += size
                prev, prior = at, int(tid)
    if prev < 0:
        raise ValueError("Empty trade file")
    tmp = file.with_suffix(".tmp")
    with tmp.open("wb") as f:
        np.save(f, out, allow_pickle=False)
    tmp.replace(file)
    print(sym, t, reader.line_num - 1, flush=True)


def run():
    jobs = [
        (sym, t)
        for sym in UNIVERSE
        for t in range(START, END + DAY, DAY)
        if archive(sym, t, "trade")[0].exists()
    ]
    with ProcessPoolExecutor(max_workers=3) as pool:
        tasks = {pool.submit(reduce_flow, j): j for j in jobs}
        for task, job in tasks.items():
            try:
                task.result()
            except Exception as e:
                print("failed", job, repr(e), flush=True)


if __name__ == "__main__":
    run()
