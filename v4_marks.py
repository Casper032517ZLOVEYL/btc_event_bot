"""Public mark price ranges for conservative liquidation checks, never signal inputs."""

from concurrent.futures import ThreadPoolExecutor
from .v34_data import START, END, ROOT
from .v4_collect import SYMS
from .v3_history import request, store
from .v32_data import read

CACHE = ROOT / "v4-marks"


def wider_range(sym, at, lo, hi, download):
    """Never convert a provisional 5m print into a confirmed one."""
    start = at // 900 * 900
    key = f"range15m-{sym}-{start}"
    path = CACHE / (key + ".json")
    if path.exists():
        page = read(CACHE, key)
    elif download:
        page = request(
            f"market/history-mark-price-candles?instId={sym}-USDT-SWAP&bar=15m&limit=1&after={(start+900)*1000}"
        )
    else:
        raise FileNotFoundError(path)
    ((stamp, op, high, low, cl, closed),) = page
    bottom, top = float(low), float(high)
    if not (
        closed == "1"
        and int(stamp) == start * 1000
        and 0 < bottom <= lo <= hi <= top < 1e12
        and bottom <= float(op) <= top
        and bottom <= float(cl) <= top
    ):
        raise ValueError("Unverified wider range " + key)
    if not path.exists():
        store(path, page)
    return bottom, top


def load(sym, start=START, end=END, download=False):
    rows = {}
    for right in range(end, start, -30000):
        key = f"{sym}-{right}"
        file = CACHE / (key + ".json")
        exists = file.exists()
        if exists:
            page = read(CACHE, key)
        elif download:
            page = request(
                f"market/history-mark-price-candles?instId={sym}-USDT-SWAP&bar=5m&limit=100&after={right*1000}"
            )
        else:
            raise FileNotFoundError(file)
        part = {}
        for stamp, op, hi, lo, cl, closed in page:
            at = int(stamp) // 1000
            if (
                closed not in ("0", "1")
                or int(stamp) % 300000 != 0
                or at in part
                or not 0
                < float(lo)
                <= min(float(op), float(cl))
                <= max(float(op), float(cl))
                <= float(hi)
                < 1e12
            ):
                raise ValueError(key)
            part[at] = (
                (float(lo), float(hi))
                if closed == "1"
                else wider_range(sym, at, float(lo), float(hi), download)
            )
        if set(part) != set(range(right - 30000, right, 300)):
            raise ValueError("Incomplete mark grid " + key)
        if not exists:
            store(file, page)
        rows.update(part)
    return {k: v for k, v in rows.items() if k >= start}


def download_one(sym):
    try:
        print(sym, len(load(sym, download=True)), flush=True)
    except Exception as exc:
        print(sym, "FAILED", exc, flush=True)


def run():
    CACHE.mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(download_one, SYMS))


if __name__ == "__main__":
    run()
