"""Public OKX L2 and trade archives. L2 days are UTC, trade days UTC+8."""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import subprocess
from .v3_history import ROOT
from .v32_data import DAY

DIR = ROOT / "v34"
END = 1797465600
START = END - 28 * DAY
UNIVERSE = ("ADA", "LINK", "ORCL", "INTC")


def archive(sym, t, kind):
    dt = datetime.fromtimestamp(t, timezone.utc)
    day = dt.strftime("%Y%m%d")
    iso = dt.date().isoformat()
    inst = f"{sym}-USDT-SWAP"
    if kind == "book":
        path = f"okx/match/orderbook/pro/L2/400lv/daily/{day}/{inst}-L2orderbook-400lv-{iso}.tar.gz"
    else:
        path = f"okex/traderecords/trades/daily/{day}/{inst}-trades-{iso}.zip"
    return DIR / path.split("/")[-1], "https://static.okx.com/cdn/" + path


def get(job):
    f, url = archive(*job)
    if f.exists():
        return
    tmp = f.with_suffix(".part")
    cmd = ["curl", "--max-time", "140", "-fLsS", "--retry", "2", "-o", str(tmp), url]
    if subprocess.run(cmd).returncode:
        print("failed", f.name, flush=True)
        return
    tmp.replace(f)
    print(f.name, f.stat().st_size, flush=True)


def collect():
    DIR.mkdir(parents=True, exist_ok=True)
    jobs = [
        (sym, t, kind)
        for t in range(END, START - DAY, -DAY)
        for sym in UNIVERSE
        for kind in ("trade", "book")
        if kind == "trade" or t < END
    ]
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(get, jobs))
    print("missing", sum(not archive(*j)[0].exists() for j in jobs))


if __name__ == "__main__":
    collect()
