"""BTC index forecasts with a separate alert gate per horizon and direction."""

import math
from dataclasses import asdict, dataclass
from statistics import stdev

HORIZON = 600
HORIZONS = (300, HORIZON)
LOOKBACK = 30
MIN_SAMPLES = 40
TARGET = 0.60
MIN_ENTRY_USDT = 5
ALERT_SECONDS = 20
MAX_DRIFT = 0.0003
DIRECTIONS = ("up", "down")
CUTOFFS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.64, 0.68, 0.72, 0.76)


@dataclass(frozen=True)
class Example:
    at: int
    features: tuple[float, ...]
    outcome: float


@dataclass(frozen=True)
class Accuracy:
    samples: int
    hits: int
    accuracy: float | None
    lower: float | None

    @property
    def qualified(self):
        return self.samples >= MIN_SAMPLES and self.lower is not None and self.lower >= TARGET


def log_ratio(price, reference):
    return math.log(price / reference)


def clamp_unit(value):
    return max(-4.0, min(4.0, value))


def features(rows, i):
    if i < LOOKBACK or rows[i][0] - rows[i - LOOKBACK][0] != LOOKBACK * 60:
        return None
    _, op, hi, lo, close = rows[i]
    prior_returns = [log_ratio(rows[j][4], rows[j - 1][4])
                     for j in range(i - LOOKBACK + 1, i + 1)]
    sigma = max(stdev(prior_returns), 0.00008)
    momentum = [clamp_unit(log_ratio(close, rows[i - n][4]) / (sigma * math.sqrt(n)))
                for n in (1, 3, 10, 30)]
    return (
        *momentum,
        clamp_unit(log_ratio(close, op) / sigma),
        (2 * close - hi - lo) / (hi - lo) if hi > lo else 0.0,
        clamp_unit(log_ratio(max(stdev(prior_returns[-10:]), 0.00008), sigma)),
    )


def examples(rows, horizon=HORIZON):
    close_by_minute = {row[0]: row[4] for row in rows}
    for i, (start, _, _, _, close) in enumerate(rows):
        future = close_by_minute.get(start + horizon)
        if future is None:
            continue
        current_features = features(rows, i)
        if current_features is not None:
            outcome = 1.0 if future > close else 0.0 if future < close else 0.5
            yield Example(start + 60, current_features, outcome)


def probability(weights, values, *, offset=0.0):
    linear = offset + weights[0] + sum(value * weight for value, weight in zip(values, weights[1:]))
    return 1 / (1 + math.exp(-max(-30, min(30, linear))))


def fit(training, *, offsets=None, intercept=True):
    weights = [0.0] * (1 + len(training[0].features))
    samples = tuple(zip(training, [0.0] * len(training) if offsets is None else offsets, strict=True))
    for _ in range(90):
        gradient = [0.0] * len(weights)
        for row, offset in samples:
            error = probability(weights, row.features, offset=offset) - row.outcome
            for i, value in enumerate((1.0, *row.features)):
                gradient[i] += error * value
        for i, total in enumerate(gradient):
            if not i and not intercept:
                continue
            penalty = 0.06 * weights[i] if i else 0.0
            weights[i] -= 0.16 * (total / len(training) + penalty)
    return weights


def measure(scores, direction, cutoff, horizon=HORIZON):
    samples = hits = 0
    next_time = 0
    for at, score, outcome in scores:
        confidence = score if direction == "up" else 1 - score
        if at < next_time or confidence <= 0.5 or confidence < cutoff:
            continue
        next_time = at + horizon
        samples += 1
        hits += outcome == (1.0 if direction == "up" else 0.0)
    return accuracy(samples, hits)


def accuracy(samples, hits):
    if not samples:
        return Accuracy(0, 0, None, None)
    rate = hits / samples
    z = 1.96
    denominator = 1 + z**2 / samples
    numerator = rate + z**2 / (2 * samples) - z * math.sqrt(
        rate * (1 - rate) / samples + z**2 / (4 * samples**2)
    )
    return Accuracy(samples, hits, rate, max(0.0, numerator / denominator))


def chronological_splits(rows, horizon=HORIZON):
    start, end = rows[0].at, rows[-1].at + horizon + 60
    train_end = start + int((end - start) * 0.55)
    calibration_end = start + int((end - start) * 0.775)
    # Every validation label must stay within its own segment.
    training = [row for row in rows if row.at + horizon < train_end]
    calibration = [row for row in rows if train_end <= row.at and row.at + horizon < calibration_end]
    validation = [row for row in rows if calibration_end <= row.at]
    return training, calibration, validation


def best_cutoff(scores, side, horizon):
    results = [(cutoff, measure(scores, side, cutoff, horizon)) for cutoff in CUTOFFS]
    passing = [(cutoff, result) for cutoff, result in results if result.qualified]
    if passing:
        return max(passing, key=lambda row: row[1].samples)
    return max(results, key=lambda row: (
        row[1].samples >= MIN_SAMPLES, row[1].lower or 0.0, row[1].samples
    ))


def validate(rows, horizon=HORIZON):
    samples = list(examples(rows, horizon))
    if len(samples) < 500:
        raise ValueError(f"连续历史样本不足，至少需要 500 条可验证的 {horizon // 60} 分钟样本")
    training, calibration, validation = chronological_splits(samples, horizon)
    if min(len(training), len(calibration), len(validation)) < 100:
        raise ValueError("训练、阈值选择或独立验证段数据不足")
    weights = fit(training)
    calibration_scores = [(row.at, probability(weights, row.features), row.outcome) for row in calibration]
    validation_scores = [(row.at, probability(weights, row.features), row.outcome) for row in validation]
    directions = {}
    for side in DIRECTIONS:
        cutoff, selected = best_cutoff(calibration_scores, side, horizon)
        result = measure(validation_scores, side, cutoff, horizon)
        directions[side] = {
            "cutoff": cutoff, "calibration": asdict(selected), **asdict(result),
            "qualified": selected.qualified and result.qualified,
        }
    return {
        "version": 1, "target": TARGET, "horizon": horizon, "weights": weights, "directions": directions,
        "validation_start": validation[0].at, "validation_end": validation[-1].at + horizon,
        "bars": len(rows), "windows": len(samples), "training_windows": len(training),
    }


def decision(report, candles, quote, now: float, horizon=HORIZON):
    if report is None or report.get("target") != TARGET or report.get("horizon") != horizon:
        return {"status": "observe", "reason": "等待独立样本验证"}
    if not any(report["directions"][side]["qualified"] for side in DIRECTIONS):
        return {"status": "observe", "reason": "独立验证未达到出信号门槛"}
    if not quote or not 0 <= now - quote[1] <= 10:
        return {"status": "observe", "reason": "OKX 指数行情暂不可用或延迟"}
    if not candles or (values := features(candles, len(candles) - 1)) is None:
        return {"status": "observe", "reason": "等待连续的已确认分钟线"}
    at = candles[-1][0] + 60
    if at <= report["validation_end"]:
        return {"status": "observe", "reason": "等待新的样本外窗口"}
    if not 0 <= now - at < ALERT_SECONDS:
        return {"status": "observe", "reason": f"等待下一个 {horizon // 60} 分钟参考入场点"}
    if abs(log_ratio(quote[0], candles[-1][4])) > MAX_DRIFT:
        return {"status": "observe", "reason": "指数已偏离参考入场价"}
    p_up = probability(report["weights"], values)
    side = "up" if p_up >= 0.5 else "down"
    score = p_up if side == "up" else 1 - p_up
    direction = report["directions"][side]
    if not direction["qualified"] or score <= 0.5 or score < direction["cutoff"]:
        return {"status": "observe", "reason": "本窗口方向强度不足"}
    return {
        "status": "signal", "at": at, "end": at + horizon, "expires": at + ALERT_SECONDS,
        "direction": side, "score": score, "entry": candles[-1][4],
        "min_entry_usdt": MIN_ENTRY_USDT,
    }
