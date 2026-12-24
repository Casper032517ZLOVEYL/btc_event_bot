"""One disjoint signal per symbol and 5m cutoff. No research dependencies."""

from dataclasses import replace
from math import ceil, isfinite, log1p
from .v3_policy import Signal, regime
from .v33_policy import enrich
from .v4_policy import confirmed as confirm_flow, posterior, FEATURES
from .okx_swaps import COINS

PLAN = "64b5d827f672b3100ad111172c11cf41f5bbb15693b5c7ea730fa9c6e12c3b43"
STYLES = ("挤压突破", "顺势回测", "区间回归", "同类补涨补跌", "相对强势", "冲击吸收")
ASSETS = ("coin", "equity")


def route(b, state, d, atr, breadth, excess15, excess60):
    _, o, h, l, c, v = b[-1]
    ref = b[-13:-1]
    recent = ref[-3:]
    boundary = max(r[2] for r in recent) if d == 1 else min(r[3] for r in recent)
    if (
        4 * sum(r[2] - r[3] for r in recent) <= 0.85 * sum(r[2] - r[3] for r in ref)
        and d * (c - boundary) > 0
    ):
        return 0, boundary
    center = sum(r[4] for r in ref[-6:]) / 6
    if state == d and l <= center <= h and d * (c - center) > 0:
        return 1, center
    low = min(r[3] for r in ref)
    high = max(r[2] for r in ref)
    width = high - low
    edge = low if d == 1 else high
    if state == 0 and width >= 2 * atr and 0 <= d * (c - edge) <= 0.30 * width:
        return 2, edge
    if breadth > 0.5 and excess15 * c <= -0.35 * atr:
        return 3, b[-4][4]
    if excess60 * c >= 0.75 * atr and d * (c - b[-4][4]) > 0:
        return 4, b[-13][4]
    wick = min(o, c) - l if d == 1 else h - max(o, c)
    if d * (c - b[-4][4]) <= -0.75 * atr and wick >= 0.25 * atr and v * 12 >= sum(r[5] for r in ref):
        return 5, l if d == 1 else h
    return None


def context(sym, history, tick, histories, btc):
    b = history[-144:]
    if len(b) != 144 or not isfinite(tick) or tick <= 0:
        return None
    at = b[-1][0] + 300
    if at % 300 or any(
        r[0] != at - (144 - i) * 300
        or not all(map(isfinite, r))
        or r[5] < 0
        or not 0 < r[3] <= min(r[1], r[4]) <= max(r[1], r[4]) <= r[2]
        or (i and abs(r[1] / b[i - 1][4] - 1) > 0.05)
        for i, r in enumerate(b)
    ):
        return None
    btc = btc[-13:]
    if len(btc) != 13 or any(r[0] != at - (13 - i) * 300 or not 0 < r[4] < 1e12 for i, r in enumerate(btc)):
        return None
    _, o, h, l, c, v = b[-1]
    atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(b[-15:-1], b[-14:])) / 14
    baseline = sum(r[2] - r[3] for r in b[-49:-1]) / 48
    if (
        not max(6 * tick, c * 0.0012) <= atr <= 0.02 * c
        or min(r[5] for r in b[-3:]) <= 0
        or h - l > 4 * max(baseline, tick)
    ):
        return None
    state, persist, eff = regime(b)
    if state == 2:
        return None
    dist = ceil(1.4 * atr / tick) * tick
    avg = sum(r[5] for r in b[-13:-1]) / 12
    cap = sum(r[5] for r in b[-3:]) * 0.01 / 15
    seed = Signal(at, sym, 0, dist, c, ())
    return seed, b, histories, atr, state, persist, eff, avg, cap, btc[-1][4] / btc[0][4] - 1


def confirmed(ctx, snapshots, buy, sell, previous, tick):
    if not ctx or buy == sell or not all(isfinite(v) and v >= 0 for v in (buy, sell)):
        return None
    seed, b, histories, atr, state, persist, eff, avg, cap, btc = ctx
    d = 1 if buy > sell else -1
    _, o, h, l, c, v = b[-1]
    base = (
        0,
        d,
        d * eff,
        persist,
        atr / c,
        d * (c - b[-4][1]) / atr,
        d * (c - o) / atr,
        log1p(v / avg),
        avg,
        tick / c,
        0,
        d * (2 * c - l - h) / max(h - l, tick),
        cap,
    )
    s = enrich(replace(seed, side=d, features=base), histories)
    if not s:
        return None
    f = s.features
    candidate = route(
        b,
        state,
        d,
        atr,
        f[FEATURES.index("breadth_15m")],
        f[FEATURES.index("excess_15m")],
        f[FEATURES.index("excess_1h")],
    )
    if candidate is None:
        return None
    style, edge = candidate
    if style == 2:
        if max(r[2] for r in b[-13:-1]) - min(r[3] for r in b[-13:-1]) < 2 * s.distance:
            return None
    elif style in (0, 1, 4) and f[FEATURES.index("efficiency_15m")] < -0.35:
        return None
    s = replace(s, features=(style,) + f[1:10] + (d * (c - edge) / atr,) + f[11:])
    confidence = posterior(b)[2 if style == 2 else int(d < 0)]
    return confirm_flow((s, confidence, btc * d), snapshots, buy, sell, previous, tick)


def accepted(s, pools):
    asset = "coin" if s.symbol in COINS else "equity"
    return len(s.features) == len(FEATURES) and s.features[0] in pools.get(asset, ())


def passed(windows):
    return (
        len(windows) == 3
        and sum(w["trades"] for w in windows) >= 30
        and sum(w["gross"] for w in windows) > 0
        and sum(w["gross"] > 0 for w in windows) >= 2
        and not any(w["flags"] for w in windows)
    )


def valid_selection(history, model, choice):
    """Require the exact admitted families and profitable development evidence at startup."""
    from .v34_data import START, DAY
    from .v4_policy import MAX_DD

    execution = model["execution"]
    dev = history["development"]
    if (
        history["version"] != 5
        or model["mode"] != "runner"
        or model["state"] != "rule"
        or execution not in ("market", "limit")
        or model["family"] not in ("linear", "tree", "meta")
        or not set(model["models"]).issubset(ASSETS)
    ):
        return False
    pool = {asset: [] for asset in ASSETS}
    for asset in ASSETS:
        for style in range(len(STYLES)):
            r = dev["raw"][f"{execution}-{asset}-{style}"]
            windows = r["windows"]
            if (
                r["asset"] != asset
                or r["style"] != style
                or r["execution"] != execution
                or [(w["start"], w["end"]) for w in windows]
                != [(START + a * DAY, START + b * DAY) for a, b in ((0, 4), (4, 8), (8, 13))]
                or any(not isfinite(w["gross"]) or w["trades"] < 0 for w in windows)
                or r["passed"] != passed(windows)
            ):
                return False
            if r["passed"]:
                pool[asset].append(style)
    chosen = dev["results"][choice]
    metrics = chosen["selection"]
    return (
        pool == model["pools"] == dev["pools"][execution]
        and all(
            pool[a]
            and not chosen["calibration"][a].get("issue")
            and chosen["calibration"][a]["calibration"] >= 20
            and chosen["calibration"][a]["slope"] > 0
            for a in model["models"]
        )
        and chosen["status"] == "可比较"
        and metrics["trades"] > 0
        and metrics["stress_trades"] > 0
        and all(isfinite(metrics[k]) and metrics[k] > 0 for k in ("net", "stress_net"))
        and all(0 <= metrics[k] < MAX_DD for k in ("drawdown", "stress_dd"))
        and not metrics["flags"]
        and not metrics["stress_flags"]
    )
