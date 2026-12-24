"""Public monthly OKX funding archives for the additional 42 days."""

import csv, io, zipfile, subprocess
from concurrent.futures import ThreadPoolExecutor
from math import isfinite, isclose
from .v13_data import START, END, COINS, d, verify

CACHE = d.ROOT / "v13-funding"


def rows(blob, symbol):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        (member,) = z.namelist()
        table = csv.reader(io.StringIO(z.read(member).decode("utf-8-sig")))
        if next(table) != ["instrument_name", "funding_rate", "funding_time"]:
            raise ValueError("Invalid funding columns")
        for inst, v, stamp in table:
            if inst != symbol + "-USDT-SWAP" or int(stamp) % 1000 or not isfinite(float(v)):
                raise ValueError("Invalid funding record")
            yield int(stamp) // 1000, float(v)


def calendar(symbol, download=False):
    dates = {}
    for month in ("2026-08", "2026-09"):
        file = CACHE / f"{symbol}-USDT-SWAP-fundingrates-{month}.zip"
        if download and not file.exists():
            url = f"https://static.okx.com/cdn/okex/traderecords/swaprates/monthly/{month.replace('-','')}/{file.name}?v=1001"
            blob = subprocess.check_output(
                ["curl", "-qfsSL", "--proto", "=https", "--retry", "3", "--max-time", "25", url]
            )
            if not list(rows(blob, symbol)):
                raise ValueError("Empty funding archive")
            tmp = file.with_suffix(".tmp")
            tmp.write_bytes(blob)
            tmp.replace(file)
        for t, rate in rows(file.read_bytes(), symbol):
            if START <= t <= END:
                if t in dates:
                    raise ValueError("Duplicate funding")
                dates[t] = rate
    if set(dates) != set(range(START, END + 1, 28800)):
        raise ValueError(("Unexpected funding dates", symbol, len(dates)))
    prior = d.rates(symbol)
    if any(not isclose(dates[k], prior[k], abs_tol=1e-12) for k in prior.keys() & dates.keys()):
        raise ValueError("Funding overlap conflict " + symbol)
    return dates


if __name__ == "__main__":
    verify()
    CACHE.mkdir(exist_ok=True)
    with ThreadPoolExecutor(4) as pool:
        for sym, dates in zip(COINS, pool.map(lambda s: calendar(s, True), COINS)):
            print(sym, len(dates))
