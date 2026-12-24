"""Older public hourly candles for direction checks only. No artificial fills."""

from concurrent.futures import ThreadPoolExecutor
from .v3_history import ROOT, request, store
from .v32_data import read, DAY
from .v7_history import FIRST, checked
from .okx_swaps import COINS

LEFT = FIRST - 126 * DAY
CACHE = ROOT / "v10-hourly"


def hourly(sym, download=False):
    if sym not in COINS:
        raise ValueError(sym)
    rows = []
    for right in range(FIRST, LEFT, -300 * 3600):
        key = f"{sym}-{right}"
        path = CACHE / (key + ".json")
        if not path.exists() and download:
            data = request(
                f"market/history-candles?instId={sym}-USDT-SWAP&bar=1H&limit=300&after={right*1000}"
            )
            if len(data) != 300 or any(
                r[8] != "1" or int(r[0]) != (right - 3600 * (i + 1)) * 1000 for i, r in enumerate(data)
            ):
                raise ValueError(key)
            store(path, [checked([int(r[0]) // 1000, *map(float, r[1:6])]) for r in data[::-1]])
        rows[:0] = read(CACHE, key)
    rows = [checked(r) for r in rows if r[0] >= LEFT]
    if [r[0] for r in rows] != list(range(LEFT, FIRST, 3600)):
        raise ValueError("Incomplete hourly data " + sym)
    return rows


if __name__ == "__main__":
    CACHE.mkdir(exist_ok=True, parents=True)
    with ThreadPoolExecutor(6) as pool:
        tasks = {sym: pool.submit(hourly, sym, True) for sym in COINS}
        for sym, f in tasks.items():
            print(sym, len(f.result()), flush=True)
