"""Independent December 2025 V11 market archive. Download and reduce in separate queues."""

from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from pathlib import Path
from datetime import datetime, timezone
import hashlib, csv, zipfile, io
from . import v11_data as d, v13_funding, v13_marks, v34_data, v34_books, v34_flow
from .v14_data import fetch, DAY, OUT, COINS

PLAN = "1846a9203d647954df539127a358c0d5f597de0b63837144a8768117dbe7e515"
START = int(datetime(2025, 12, 1, tzinfo=timezone.utc).timestamp())
END = START + 21 * DAY
CACHE = d.ROOT / "v15"
MANIFEST = OUT / "OKX-V15-data.json"


def verify():
    if hashlib.sha256(Path(__file__).with_name("OKX_V15_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Changed preregistration")


def month(s, kind, month, download):
    fname = f"{s}-USDT-SWAP-{kind}-{month}.zip"
    file = CACHE / fname
    folder = "swaprates" if kind == "fundingrates" else kind
    if download:
        fetch(
            f"https://static.okx.com/cdn/okex/traderecords/{folder}/monthly/{month.replace('-','')}/{fname}?v=1001",
            file,
        )
    return file


def read(s, download=False):
    data = []
    for m in ("2025-11", "2025-12"):
        with zipfile.ZipFile(month(s, "candlesticks", m, download)) as z:
            (member,) = z.namelist()
            rows = csv.reader(io.TextIOWrapper(z.open(member), encoding="utf-8-sig"))
            if next(rows) != [
                "instrument_name",
                "open",
                "high",
                "low",
                "close",
                "vol",
                "vol_ccy",
                "vol_quote",
                "open_time",
                "confirm",
            ]:
                raise ValueError("Unexpected columns")
            for inst, o, h, l, c, v, _, _, stamp, confirm in rows:
                t = int(stamp) // 1000
                if START - 6 * DAY <= t < END:
                    if inst != s + "-USDT-SWAP" or confirm != "1" or int(stamp) % 60000:
                        raise ValueError((s, t))
                    data.append((t, *map(float, (o, h, l, c, v))))
    if [x[0] for x in data] != list(range(START - 6 * DAY, END, 60)):
        raise ValueError(("minute grid", s, len(data)))
    bars = []
    for i in range(0, len(data), 5):
        b = data[i : i + 5]
        if any(
            not (0 < r[3] <= min(r[1], r[4]) <= max(r[1], r[4]) <= r[2] < 1e12 and 0 <= r[5] < 1e15)
            for r in b
        ):
            raise ValueError("bad candle")
        bars.append(
            [b[0][0], b[0][1], max(x[2] for x in b), min(x[3] for x in b), b[-1][4], sum(x[5] for x in b)]
        )
    rates = sorted(
        t
        for t, v in v13_funding.rows(month(s, "fundingrates", "2025-12", download).read_bytes(), s)
        if START <= t <= END
    )
    if rates != list(range(START, END + 1, 28800)):
        raise ValueError(("calendar", s, len(rates)))
    return bars


def setups(download=False):
    verify()
    CACHE.mkdir(exist_ok=True)
    with ThreadPoolExecutor(8) as pool:
        jobs = {s: pool.submit(read, s, download) for s in COINS}
        data = {s: f.result() for s, f in jobs.items()}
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


def obtain(job):
    if d.reduced(*job).exists():
        return False
    path, url = v34_data.archive(*job)
    owned = not path.exists()
    fetch(url.replace("/orderbook/pro/", "/orderbook/"), path)
    return owned


def reduce(job, owned):
    if not d.reduced(*job).exists():
        (v34_books.reduce_book if job[2] == "book" else v34_flow.reduce_flow)(job[:2])
    if owned and d.reduced(*job).exists():
        v34_data.archive(*job)[0].unlink(missing_ok=True)


def batch(tasks, pool, net):
    pending = [j for j in tasks if not d.reduced(*j).exists()]
    print("pending", len(pending), "/", len(tasks), flush=True)
    failures = []

    def transfer(j):
        return pool.submit(reduce, j, obtain(j)).result()

    futures = {
        net.submit(transfer, j): j
        for j in sorted(pending, key=lambda x: (x[0] not in ("ETH", "BTC", "SOL", "XRP"), x))
    }
    for i, f in enumerate(as_completed(futures), 1):
        if f.exception():
            failures.append(futures[f])
            print("failed", futures[f], repr(f.exception()), flush=True)
        if i % 4 == 0:
            print("processed", i, len(futures), flush=True)
    if failures:
        raise RuntimeError(failures)


def prepare():
    data, _, groups = setups(True)
    flows = d.trade_jobs(groups)
    items = [ctx for group in groups.values() for ctx in group]
    print("setups", len(items), "flows", len(flows), flush=True)
    with ProcessPoolExecutor(7) as pool, ThreadPoolExecutor(14) as net, ThreadPoolExecutor(4) as marks:
        checks = [marks.submit(v13_marks.marks, ctx[0].symbol, ctx[0].at, True) for ctx in items]
        batch(flows, pool, net)
        books = set()
        for ctx in items:
            if d.possible(ctx, d.volume(ctx[0].symbol, ctx[0].at, data)):
                books.update(d.needed(ctx))
        d.store(CACHE / "queue.json", sorted(books))
        print("depth days", len(books), flush=True)
        batch(books, pool, net)
        for f in checks:
            f.result()
    if any(not d.reduced(*j).exists() for j in books | flows):
        raise ValueError("Missing archive")
    d.store(MANIFEST, dict(plan=PLAN, books=sorted(books), flows=sorted(flows), shapes=len(items)))


if __name__ == "__main__":
    prepare()
