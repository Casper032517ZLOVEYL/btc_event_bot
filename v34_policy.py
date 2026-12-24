"""Independent, causal breakout, pullback and range opportunities for paper trading."""

from dataclasses import replace
from math import ceil, isfinite, log1p
from statistics import mean
from .v3_policy import Signal, regime, raw_value
from .v33_policy import EXTRA

TARGET = "orderflow_net_r"
STYLES = ("breakout", "pullback", "reclaim")
FIELDS = (
    (
        "style",
        "direction",
        "efficiency",
        "persistence",
        "atr_fraction",
        "move",
        "recovery",
        "volume",
        "volume_5m",
        "tick_fraction",
        "extension",
        "close_location",
    )
    + EXTRA
    + ("pressure", "signed_flow", "activity", "spread_r", "liquidity_cap")
)
PLAN = "9b18c876582577dc5919b3e963efa66cb076b2fc4c9aa7ee024fc35b2a13b06a"


def route(b, state, atr):
    last = b[-1]
    c = last[4]
    if state in (-1, 1):
        d = state
        ref = b[-14:-2]
        edge = max(r[2] for r in ref) if d > 0 else min(r[3] for r in ref)
        if min(d * (r[4] - edge) for r in b[-2:]) > 0:
            return 0, d, edge
        mid = mean(r[4] for r in b[-13:-1])
        if d * (b[-3][1] - last[1]) >= 0.25 * atr and d * (c - last[1]) >= 0.1 * atr and d * (c - mid) >= 0:
            return 1, d, mid
    elif state == 0:
        ref = b[-13:-1]
        hi = max(r[2] for r in ref)
        lo = min(r[3] for r in ref)
        if lo < c < hi and (last[3] < lo) != (last[2] > hi):
            d = 1 if last[3] < lo else -1
            if d * (c - last[1]) > 0:
                return 2, d, lo if d > 0 else hi
    return None


def signal(symbol, bars, tick):
    b = bars[-144:]
    if len(b) != 144 or not isfinite(tick) or tick <= 0:
        return None
    if any(
        not all(map(isfinite, r))
        or r[0] % 300
        or r[5] < 0
        or not 0 < r[3] <= min(r[1], r[4]) <= max(r[1], r[4]) <= r[2]
        for r in b
    ):
        return None
    if any(y[0] - x[0] != 300 or abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(b, b[1:])):
        return None
    c = b[-1][4]
    atr = mean(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(b[-15:-1], b[-14:]))
    if atr < max(6 * tick, c * 0.0012) or min(r[5] for r in b[-3:]) <= 0:
        return None
    state, persist, eff = regime(b)
    setup = route(b, state, atr)
    if not setup:
        return None
    style, d, edge = setup
    avg = mean(r[5] for r in b[-13:-1])
    cap = sum(r[5] for r in b[-3:]) * 0.01 / 15
    features = (
        style,
        d,
        eff * d,
        persist,
        atr / c,
        d * (c - b[-4][1]) / atr,
        d * (c - b[-1][1]) / atr,
        log1p(b[-1][5] / avg),
        avg,
        tick / c,
        d * (c - edge) / atr,
        d * (2 * c - b[-1][2] - b[-1][3]) / max(b[-1][2] - b[-1][3], tick),
        cap,
    )
    return Signal(b[-1][0] + 300, symbol, d, ceil(1.4 * atr / tick) * tick, c, features)


def book_pressure(s, books):
    # Inputs are the last known L2 snapshots before t+6,...,t+10 and [t-20,t+10) taker contracts.
    if len(books) != 5:
        return None
    pressures = []
    for i, row in enumerate(books, 6):
        at, bid, ask, bq, aq, bd, ad = row
        if (
            not all(map(isfinite, row))
            or not 0 < (s.at + i) * 1000 - at < 5000
            or not 0 < bid < ask
            or not 0 < bq <= bd
            or not 0 < aq <= ad
        ):
            return None
        pressures.append(s.side * (bd - ad) / (bd + ad))
    pressure = mean(pressures)
    if pressure <= 0 or sum(v > 0 for v in pressures) < 3:
        return None
    if s.side * (bq - aq) / (bq + aq) < -0.5 or ask - bid > min(0.0006 * s.anchor, 0.1 * s.distance):
        return None
    return pressure, (ask - bid) / s.distance


def confirm(s, books, buy, sell):
    if not all(isfinite(x) and x >= 0 for x in (buy, sell)) or buy + sell <= 0:
        return None
    book = book_pressure(s, books)
    if not book:
        return None
    signed = s.side * (buy - sell) / (buy + sell)
    activity = (buy + sell) * 10 / s.features[8]
    if signed <= 0 or activity < 0.25:
        return None
    extras = (book[0], signed, log1p(activity), book[1])
    return replace(s, features=s.features[:-1] + extras + s.features[-1:])


def style(s):
    return STYLES[int(s.features[0])]


def expected_net(model, s):
    if (
        model.get("fields") != list(FIELDS)
        or len(s.features) != len(FIELDS)
        or not all(map(isfinite, s.features))
    ):
        raise ValueError("Missing depth or context")
    x = [max(lo, min(hi, v)) for v, lo, hi in zip(s.features, model["lower"], model["upper"])]
    score = raw_value(model, x) * model["slope"] + model["intercept"]
    if not isfinite(score):
        raise ValueError("Invalid forecast")
    return score


def admissible(s, bid, ask, bq, aq):
    return (
        0 < bid < ask
        and min(bq, aq) > 0
        and s.side * (bq - aq) / (bq + aq) >= -0.5
        and ask - bid <= min(0.0006 * s.anchor, 0.1 * s.distance)
    )


def validated(report, model):
    return validate_flow(report, model, TARGET, "split", PLAN)


def validate_flow(report, model, target, mode, plan):
    from .v34_data import END, UNIVERSE, DAY
    from .v32_policy import model_id, calibration_issue
    from .v3_policy import accept

    if not report.get("passed") or not accept(report):
        return False
    if not (
        model.get("version") == 3
        and model.get("target") == target
        and model.get("mode") == mode
        and model.get("choice") == report.get("choice") == "regime-ridge"
        and model.get("universe") == list(UNIVERSE)
        and report.get("plan") == model.get("plan") == plan
        and report.get("model_id") == model_id(model)
        and model.get("cutoff") == report.get("cutoff") == END
        and model.get("models")
    ):
        return False
    counts = report["counts"]
    if (
        counts.get("volume_conflicts") != 0
        or counts.get("no_context")
        or counts.get("bars") != 28 * 288 * len(UNIVERSE)
    ):
        return False
    if [(w["start"], w["end"]) for w in report["windows"]] != [
        (END - i * DAY, END - (i - 3) * DAY) for i in (9, 6, 3)
    ]:
        return False
    if any(
        w.get("gaps") != 0 or w.get("stress_gaps") != 0
        for w in [report, report["selection"][model["choice"]], *report["windows"]]
    ):
        return False
    return all(
        name in STYLES
        and m.get("target") == target
        and m.get("fields") == list(FIELDS)
        and m.get("cutoff") == END
        and m.get("mode") == mode
        and m.get("choice") == "ridge-" + mode
        and not calibration_issue(report["calibration"][name], m)
        for name, m in model["models"].items()
    )
