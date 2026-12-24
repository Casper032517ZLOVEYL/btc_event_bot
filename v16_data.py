"""Separate, resumable archive acquisition. No portfolio or P&L access."""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from pathlib import Path
import csv, io, zipfile
import numpy as np
from . import v15_data as prev, v16_policy as p
from .v15_data import d, DAY, OUT, COINS, v13_funding
from .v14_cache import digest
from .v13_data import eligible

START = int(datetime(2025, 11, 8, tzinfo=timezone.utc).timestamp())
END = START + 9 * DAY
DEV = (d.FIRST, d.END)
TEST = (START, END)
CACHE = d.ROOT / "v16"
MANIFEST = OUT / "OKX-V16-data.json"
PLAN = "2b668b3502a62478a844f2e1cb9598a279a762f1bc587a1b033cbdc6087e2b1e"


def verify():
    if digest(Path(__file__).with_name("OKX_V16_PLAN.md")) != PLAN or END > prev.START - 6 * DAY:
        raise ValueError("Protocol or split changed")


def read(s, download=False):
    data = []
    for m in ("2025-11",):
        with zipfile.ZipFile(prev.month(s, "candlesticks", m, download)) as z:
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
        for t, v in v13_funding.rows(prev.month(s, "fundingrates", "2025-11", download).read_bytes(), s)
        if START <= t <= END
    )
    if rates != list(range(START, END + 1, 28800)):
        raise ValueError(("calendar", s, len(rates)))
    return bars


def verify_volumes(bars, flows, start, end):
    matched = 0
    for s, day, kind in flows:
        raw = np.load(d.reduced(s, day, kind), allow_pickle=False)
        if raw.shape != (DAY, 2) or not np.isfinite(raw).all() or raw.min() < 0:
            raise ValueError(("bad flow", s, day))
        volumes = raw.reshape(288, 300, 2).sum(axis=(1, 2))
        for i, v in enumerate(volumes):
            at = day - 28800 + i * 300
            if start <= at < end:
                b = bars[s][(at - start + 6 * DAY) // 300]
                if b[0] != at or not np.isclose(v, b[5], rtol=1e-9, atol=1e-5):
                    raise ValueError(("volume mismatch", s, at))
                matched += 1
    return matched


def scan(pair, download=False):
    verify()
    if pair == DEV:
        bars, specs = d.histories(*DEV)
    elif pair == TEST:
        with ThreadPoolExecutor(6) as pool:
            bars = dict(zip(COINS, pool.map(lambda s: read(s, download), COINS)))
        specs = d.read(d.ROOT / f"bars-{d.LAST}-28", "specs")
    else:
        raise ValueError("Unknown archive")
    a, b = pair
    clock = d.Clock(60, bars)
    groups = {}
    meta = {}
    for t in range(a, b, 900):
        if t == d.FIRST:
            continue
        i = (t - a + 6 * DAY) // 300
        peers = {s: x[i - 49 : i] for s, x in bars.items()}
        for s in COINS:
            h = bars[s][i - 144 : i]
            tick = specs[s]["tickSz"]
            args = s, h, tick, peers, bars["BTC"][i - 13 : i]
            control = clock.context(*args) if t % 3600 == 0 else None
            if control and (control[0].features[0] != 1 or control[0].side != -1):
                control = None
            new = p.context(clock, *args)
            space = p.room(h) if new else None
            # Spread is positive, so this lower bound can only drop impossible entries.
            if pair == TEST and new and space < p.MULTIPLE * (2 * (p.FEE + p.SLIP) * h[-1][4] + 2 * tick):
                new = None
            if new or control:
                groups.setdefault((s, t // DAY * DAY), []).append(new or control)
                meta[s, t] = control, new, space
    return bars, specs, groups, meta


def prepare():
    CACHE.mkdir(exist_ok=True)
    bars, _, groups, meta = scan(TEST, True)
    flows = d.trade_jobs(groups)
    print("shapes", len(meta), "flows", len(flows), flush=True)
    with ProcessPoolExecutor(7) as pool, ThreadPoolExecutor(15) as net, ThreadPoolExecutor(4) as marks:
        prev.batch(flows, pool, net)
        valid = eligible(bars, groups)
        books = set().union(*(d.needed(ctx) for ctx in valid))
        print("eligible", len(valid), "books", len(books), flush=True)
        d.store(CACHE / "queue.json", sorted(books))
        checks = [marks.submit(prev.v13_marks.marks, x[0].symbol, x[0].at, True) for x in valid]
        prev.batch(books, pool, net)
        for f in checks:
            f.result()
    d.store(MANIFEST, dict(plan=PLAN, books=sorted(books), flows=sorted(flows), shapes=len(meta)))


if __name__ == "__main__":
    prepare()
