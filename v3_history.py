"""Download dated, completed public perpetual bars for a reproducible V3 study."""

import json
import math
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .storage import DEFAULT_INDEX_DB
from .okx_swaps import SYMBOLS, PERIOD

ROOT = DEFAULT_INDEX_DB.parent / "okx-v3"
lock = threading.Lock()


def request(endpoint):
    for attempt in range(4):
        with lock:
            time.sleep(0.16)
        try:
            response = subprocess.check_output(
                ["curl", "-fsS", "--max-time", "12", "https://www.okx.com/api/v5/" + endpoint]
            )
            data = json.loads(response)
            if data["code"] == "0" and data["data"]:
                return data["data"]
        except (subprocess.CalledProcessError, ValueError, KeyError):
            pass
        time.sleep(attempt + 1)
    raise RuntimeError(endpoint)


def download(inst, folder, end, days):
    start = end - days * 86400
    file = folder / (SYMBOLS[inst] + ".json")
    if file.exists():
        return
    bars = {}
    cursor = end
    while cursor > start:
        rows = request(f"market/history-candles?instId={inst}&bar=5m&limit=300&after={cursor*1000}")
        for row in rows:
            t = int(row[0]) // 1000
            if row[8] != "1" or t < start or t >= end:
                continue
            o, h, l, c, vol = map(float, row[1:6])
            if not (
                0 < l <= min(o, c) <= max(o, c) <= h
                and vol >= 0
                and all(map(math.isfinite, (o, h, l, c, vol)))
                and t % PERIOD == 0
            ):
                raise ValueError((inst, t))
            bars[t] = [t, o, h, l, c, vol]
        new = min(int(row[0]) // 1000 for row in rows)
        if new >= cursor:
            raise ValueError(inst)
        cursor = new
    temp = file.with_suffix(".tmp")
    temp.write_text(json.dumps([bars[k] for k in sorted(bars)]))
    temp.replace(file)
    print(inst, len(bars), flush=True)


def calendar(inst, end, days):
    cursor = end + 1  # include the settlement exactly on the cutoff if available
    rates = {}
    while cursor >= end - days * 86400:
        rows = request(f"public/funding-rate-history?instId={inst}&limit=100&after={cursor*1000}")
        for row in rows:
            rates[int(row["fundingTime"]) // 1000] = float(row["realizedRate"])
        if min(rates) >= cursor:
            raise ValueError("Incomplete funding history for " + inst)
        cursor = min(rates)
    if max(rates) != end:
        raise ValueError("Stale calendar for " + inst)
    return SYMBOLS[inst], rates


def store(file, data):
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False))
    tmp.replace(file)


def fetch(end, days=28):
    if end > time.time() or end % (8 * 3600):
        raise ValueError("Use a completed 8h funding cutoff")
    folder = ROOT / f"bars-{end}-{days}"
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / "specs.json").exists():
        data = request("public/instruments?instType=SWAP")
        specs = {
            SYMBOLS[r["instId"]]: {k: float(r[k]) for k in ("tickSz", "lotSz", "minSz", "ctVal")}
            for r in data
            if r["instId"] in SYMBOLS
            and r["state"] == "live"
            and r["ctType"] == "linear"
            and r["settleCcy"] == "USDT"
        }
        if set(specs) != set(SYMBOLS.values()):
            raise ValueError("Missing instrument specifications")
        store(folder / "specs.json", specs)
    with ThreadPoolExecutor(max_workers=6) as pool:
        if not (folder / "funding.json").exists():
            rates = dict(pool.map(lambda i: calendar(i, end, days), SYMBOLS))
            store(folder / "funding.json", rates)
        jobs = [pool.submit(download, i, folder, end, days) for i in SYMBOLS]
        for job in jobs:
            job.result()
    return folder


if __name__ == "__main__":
    print(fetch(int(time.time()) // 86400 * 86400))
