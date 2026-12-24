"""Unseen older hourly data. Directional diagnostic only, no fill or P&L."""

from .v10_history import LEFT, DAY, hourly, COINS, ROOT, read
from .v10_policy import trend, recross
from .v32_data import LAST


def evaluate():
    specs = read(ROOT / f"bars-{LAST}-28", "specs")
    out = {side: [[] for _ in range(3)] for side in (-1, 1)}
    for sym in COINS:
        rows = hourly(sym)
        busy = 0
        for i in range(144, len(rows) - 5):
            t = rows[i][0]
            if t < busy:
                continue
            block = (i - 144) // 960
            if i + 5 >= 144 + 960 * (block + 1):
                continue
            b = rows[i - 144 : i]
            state = trend(b, specs[sym]["tickSz"])
            if not state:
                continue
            d, _, _, atr = state
            if recross(b, d, sum(r[4] for r in b[-7:-1]) / 6, atr):
                out[d][block].append(10000 * d * (rows[i + 5][1] / rows[i + 1][1] - 1))
                busy = t + 5 * 3600
    return {
        str(side): [
            dict(
                start=LEFT + (6 + i * 40) * DAY,
                n=len(v),
                wins=sum(x > 0 for x in v),
                mean_bp=sum(v) / len(v) if v else None,
            )
            for i, v in enumerate(w)
        ]
        for side, w in out.items()
    }
