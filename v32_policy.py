"""V3.2 pullbacks. Only completed history is visible to the signal."""

from math import ceil, floor, isfinite
from .v31_factors import signal as base_signal, FIELDS as BASE
from .v3_policy import Signal, adverse, raw_value

FIELDS = BASE + ("pullback_atr", "recovery_atr", "liquidity_cap")
TARGET = "pullback_net_r"


def signal(symbol, bars, tick):
    if len(bars) < 144:
        return None
    # Cheap pre-filter before computing the full set of factors.
    c = bars[-1][4]
    if (c - bars[-1][1]) * (c - bars[-3][1]) > 0:
        return None
    s = base_signal(symbol, bars, tick)
    if not s or not s.features[2] or s.features[-2] > 0.25:
        return None
    atr = s.features[11] * c
    d = s.side
    depth = d * (bars[-3][1] - bars[-1][1]) / atr
    recovery = d * (c - bars[-1][1]) / atr
    if not 0.35 <= depth <= 2.5 or recovery < 0.10 or s.features[15] < 0:
        return None
    cap = sum(b[5] for b in bars[-3:]) * 0.01 / 15
    return Signal(s.at, s.symbol, d, s.distance, s.anchor, s.features + (depth, recovery, cap))


def limit(s, tick):
    raw = s.anchor * (1 - s.side * 0.10 * s.features[11])
    return (floor(raw / tick + 1e-9) if s.side > 0 else ceil(raw / tick - 1e-9)) * tick


def crossed(s, quote, tick, multiplier=1):
    px = adverse(quote, s.side, tick, multiplier)
    return s.side * (limit(s, tick) - px) >= tick * 0.999999


def expected_net(model, s):
    if (
        model["fields"] != list(FIELDS)
        or len(s.features) != len(FIELDS)
        or not all(map(isfinite, s.features))
    ):
        raise ValueError("Invalid pullback features")
    x = [max(lo, min(hi, v)) for v, lo, hi in zip(s.features, model["lower"], model["upper"])]
    pred = raw_value(model, x) * model["slope"] + model["intercept"]
    if not isfinite(pred):
        raise ValueError("Invalid pullback forecast")
    return pred


def model_id(model):
    import hashlib, json

    return hashlib.sha256(json.dumps(model, sort_keys=True, allow_nan=False).encode()).hexdigest()


def calibration_issue(report, model):
    # Release guard only. Never discard a losing historical experiment.
    if report.get("calibration", 0) < 20:
        return "校准成交不足20笔"
    if not 0 < model.get("slope", 0) <= 1:
        return "校准后预测无区分度"
    return None


def validated(report, model):
    from .v3_policy import accept

    return (
        report.get("passed") is True
        and accept(report)
        and not calibration_issue(report, model)
        and model.get("version") == 3
        and model.get("target") == TARGET
        and model.get("fields") == list(FIELDS)
        and model.get("mode") == "split"
        and model.get("choice") == report["choice"]
        and model.get("cutoff") == report["cutoff"]
        and report.get("model_id") == model_id(model)
        and report.get("missing") == 0
        and report.get("conflicts") == 0
    )
