"""Expand public 5m candles only. No account data or synthetic order books."""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from math import isfinite
from threading import Lock
import time
import subprocess
from .v34_data import START, END, DAY
from .v32_data import ROOT, BATCHES, read
from .okx_swaps import SYMBOLS
from .v3_history import store

FIRST = END - 180 * DAY
JOIN = min(t - n * DAY for t, n in BATCHES)
CACHE = Path(__file__).parent / "data" / "v7"
N = 300
throttle = Lock()


def checked(row):
    t, o, h, l, c, v = row
    if not (all(map(isfinite, row)) and t % 300 == 0 and 0 < l <= min(o, c) <= max(o, c) <= h and v >= 0):
        raise ValueError(f"Invalid bar {t}")
    return row


def page(sym, right):
    if sym not in SYMBOLS.values() or right not in range(JOIN, FIRST, -N * 300):
        raise ValueError("Unknown history request")
    target = CACHE / f"{sym}-{right}.json"
    if target.exists():
        return
    url = f"https://www.okx.com/api/v5/market/history-candles?instId={sym}-USDT-SWAP&bar=5m&limit={N}&after={right*1000}"
    for attempt in range(5):
        with throttle:
            time.sleep(0.12)
        try:
            reply = json.loads(subprocess.check_output(["curl", "-q", "--max-time", "25", "-fsS", url]))
            if reply["code"] != "0":
                raise ValueError("OKX code " + reply["code"])
            rows = []
            for r in reply["data"]:
                if r[8] != "1" or int(r[0]) % 300000:
                    raise ValueError("Incomplete candle")
                rows.append(checked([int(r[0]) // 1000, *map(float, r[1:6])]))
            if [r[0] for r in rows] != [right - 300 * (i + 1) for i in range(len(rows))]:
                raise ValueError("Unexpected candle times")
            store(target, rows[::-1])
            return
        except (subprocess.CalledProcessError, ValueError, KeyError) as err:
            if attempt == 4:
                raise RuntimeError((sym, right, str(err)))
            time.sleep(2**attempt)


def download():
    CACHE.mkdir(parents=True, exist_ok=True)
    tasks = [
        (s, t)
        for t in range(JOIN, FIRST, -N * 300)
        for s in SYMBOLS.values()
        if not (CACHE / f"{s}-{t}.json").exists()
    ]
    print("pending", len(tasks), flush=True)
    errors = []
    with ThreadPoolExecutor(10) as pool:
        for i, job in enumerate(as_completed([pool.submit(page, *j) for j in tasks]), 1):
            try:
                job.result()
            except RuntimeError as err:
                errors.append(str(err))
            if i % 100 == 0 or i == len(tasks):
                print(i, len(tasks), "failed", len(errors), flush=True)
    if errors:
        raise RuntimeError(errors[:5])


def common_first():
    cutoff = JOIN
    for right in range(JOIN, FIRST, -N * 300):
        if not all((CACHE / f"{sym}-{right}.json").exists() for sym in SYMBOLS.values()):
            break
        cutoff = max(FIRST, right - N * 300)
    return cutoff


def history(sym, first=FIRST):
    # Entirely before the book training period. A missing interior bar is an error.
    allbars = []
    for right in reversed(range(JOIN, first, -N * 300)):
        allbars.extend(read(CACHE, f"{sym}-{right}"))
    for t, n in reversed(BATCHES):
        if t - n * DAY < START:
            allbars.extend(read(ROOT / f"bars-{t}-{n}", sym))
    bars = [checked(b) for b in allbars if first <= b[0] < START]
    if not bars or bars[0][0] != first or [r[0] for r in bars] != list(range(first, START, 300)):
        raise ValueError(f"{sym} incomplete history ({len(bars)} candles)")
    return bars


def rates(sym):
    result = {}
    for t, n in reversed(BATCHES):
        block = read(ROOT / f"bars-{t}-{n}", "funding")[sym]
        for k, v in block.items():
            stamp = int(k)
            if t - n * DAY <= stamp <= t:
                if stamp % 28800 or not isfinite(v) or result.get(stamp, v) != v:
                    raise ValueError("Funding conflict")
                result[stamp] = v
    if set(result) != set(range(JOIN, END + 2 * DAY + 1, 28800)):
        raise ValueError("Funding grid " + sym)
    return result


if __name__ == "__main__":
    download()
    for s in SYMBOLS.values():
        print(s, len(history(s)), len(rates(s)), flush=True)
