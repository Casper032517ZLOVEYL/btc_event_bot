"""Point-in-time OKX archive for the previously unused May holdout."""

from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from pathlib import Path
import io, csv, zipfile, hashlib, json, subprocess, time, shutil
from . import v11_data as d, v13_funding, v13_marks, v34_data, v34_books
from .v9_policy import aggregate
from .v11_data import DAY, OUT, COINS

PLAN = "dc69125e065c0fef86f0c93f516f22928fe3f6ab2cfd2538afc7830811443672"
START = 1777593600
END = START + 28 * DAY
CACHE = d.ROOT / "v14"
MANIFEST = OUT / "OKX-V14-data.json"


def verify():
    if hashlib.sha256(Path(__file__).with_name("OKX_V14_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Changed preregistration")


def fetch(url, file):
    if file.exists():
        return
    part = file.with_suffix(".partial14")
    for i in range(7):
        if shutil.disk_usage(file.parent).free < 12 * 1024**3:
            raise OSError("Low disk")
        result = subprocess.run(
            [
                "curl",
                "-qfsSL",
                "--proto",
                "=https",
                "--connect-timeout",
                "12",
                "--speed-limit",
                "8192",
                "--speed-time",
                "22",
                "--max-time",
                "240",
                "-C",
                "-",
                "-o",
                str(part),
                url,
            ]
        )
        if not result.returncode:
            part.replace(file)
            return
        if result.returncode in (33, 36):
            part.unlink(missing_ok=True)
        if result.returncode == 22:
            break
        time.sleep(min(i + 1, 5))
    raise IOError(url)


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
    for m in ("2026-04", "2026-05"):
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
        for t, v in v13_funding.rows(month(s, "fundingrates", "2026-05", download).read_bytes(), s)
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


def collect(j):
    if d.reduced(*j).exists():
        return
    file, url = v34_data.archive(*j)
    owned = not file.exists()
    if j[2] == "book":
        url = url.replace("/orderbook/pro/", "/orderbook/")
    fetch(url, file)
    if j[2] == "trade":
        from .v34_flow import reduce_flow

        reduce_flow(j[:2])
    else:
        v34_books.reduce_book(j[:2])
    if owned and d.reduced(*j).exists():
        file.unlink()


def prepare():
    data, _, groups = setups(True)
    flows = d.trade_jobs(groups)
    items = [ctx for group in groups.values() for ctx in group]
    print("setups", len(items), "flow files", len(flows), flush=True)
    books = set()
    with ProcessPoolExecutor(9) as pool, ThreadPoolExecutor(3) as marks:

        def priority(j):
            return (
                (
                    ["BTC", "ETH", "SOL", "XRP", "DOGE"].index(j[0])
                    if j[0] in ["BTC", "ETH", "SOL", "XRP", "DOGE"]
                    else 5
                ),
                j,
            )

        futures = {pool.submit(collect, j): j for j in sorted(flows, key=priority)}
        later = []
        checks = [marks.submit(v13_marks.marks, ctx[0].symbol, ctx[0].at, True) for ctx in items]
        completed = set()
        pending = list(items)
        for f in as_completed(futures):
            f.result()
            completed.add(futures[f])
            for ctx in pending[:]:
                s = ctx[0]
                if d.trade_jobs({(s.symbol, 0): [ctx]}) <= completed:
                    pending.remove(ctx)
                    if d.possible(ctx, d.volume(s.symbol, s.at, data)):
                        for job in d.needed(ctx) - books:
                            later.append(pool.submit(collect, job))
                            books.add(job)
        if pending:
            raise ValueError("flow incomplete")
        print("books", len(books), flush=True)
        for i, f in enumerate(as_completed(later), 1):
            f.result()
            print("done", i, len(books), flush=True)
        for f in checks:
            f.result()
    if any(not d.reduced(*j).exists() for j in books | flows):
        raise ValueError("Missing archive")
    d.store(MANIFEST, dict(plan=PLAN, books=sorted(books), flows=sorted(flows), shapes=len(items)))


if __name__ == "__main__":
    prepare()
