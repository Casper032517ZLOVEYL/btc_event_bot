"""Cache an additional, closed 4-hour interval of public OKX bars for frozen inference."""

from concurrent.futures import ThreadPoolExecutor
import time
from .v3_history import ROOT, SYMBOLS, request, store
from .v32_data import read, page, LAST
from .v32_policy import signal, limit
from .v3_policy import entry_filter, size_for
from .swap_paper import CAPITAL

START = LAST + 57600
END = START + 14400
DIR = ROOT / f"context-extra-{END}"


def extra(inst):
    sym = SYMBOLS[inst]
    f = DIR / (sym + ".json")
    if f.exists():
        return
    data = request(f"market/history-candles?instId={inst}&bar=5m&limit=60&after={END*1000}")
    bars = sorted(
        [
            [int(r[0]) // 1000, *map(float, r[1:6])]
            for r in data
            if r[8] == "1" and START * 1000 <= int(r[0]) < END * 1000
        ]
    )
    if [r[0] for r in bars] != list(range(START, END, 300)):
        raise ValueError(sym)
    funding = request("public/funding-rate?instId=" + inst)[0]
    if int(funding["fundingTime"]) // 1000 != START + 28800 or int(funding["ts"]) // 1000 < END:
        raise ValueError("Unverified funding interval")
    store(f, dict(bars=bars, funding=int(funding["fundingTime"]) // 1000))


def collect():
    if time.time() < END:
        raise ValueError("Not yet closed")
    DIR.mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(extra, SYMBOLS))
    for s, _, _ in setups():
        page(s.symbol, s.at + 1800)


def history(sym):
    return read(ROOT / f"bars-{START}-1", sym)[-144:] + read(DIR, sym)["bars"]


def setups():
    specs = read(ROOT / f"bars-{START}-1", "specs")
    for sym, spec in specs.items():
        bars = history(sym)
        funding = read(DIR, sym)["funding"]
        for i in range(144, len(bars) - 6):
            s = signal(sym, bars[i - 144 : i], spec["tickSz"])
            if s:
                px = limit(s, spec["tickSz"])
                if entry_filter(s, px, funding) and size_for(s, px, spec, CAPITAL, CAPITAL, s.features[-1]):
                    yield s, spec, bars[i : i + 6]


if __name__ == "__main__":
    collect()
    print("complete", len(list(setups())))
