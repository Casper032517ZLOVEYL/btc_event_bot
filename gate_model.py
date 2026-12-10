"""Small, predeclared alternatives for the Gate mid-round model."""

from math import log, sqrt

from .signals import Example, clamp_unit, fit, probability


def market_probability(values):
    return (values[-1] + 1) / 2


def market_log_odds(values):
    market = min(0.9999, max(0.0001, market_probability(values)))
    return log(market / (1 - market))


def model_features(kind, values):
    if kind == "original":
        return values
    gap, remaining, _, drift, has_prior, _ = values
    scale = sqrt(max(remaining, 0.1))
    time_scaled = (clamp_unit(gap / scale), clamp_unit(drift / scale))
    if kind == "market_twap":
        return (gap, remaining - 0.5, drift, has_prior, *time_scaled)
    return (*values, *time_scaled)


def fit_model(kind, examples):
    if kind == "market":
        return []
    offsets = [market_log_odds(row.features) for row in examples] if kind == "market_twap" else None
    return fit([Example(row.at, model_features(kind, row.features), row.outcome) for row in examples], offsets=offsets)


def model_probability(kind, weights, values):
    if kind == "market":
        return market_probability(values)
    if kind == "market_twap":
        return probability(weights, model_features(kind, values), offset=market_log_odds(values))
    score = probability(weights, model_features(kind, values))
    if kind == "market_blend":
        return (score + market_probability(values)) / 2
    return score


def model_candidates(training):
    original = fit_model("original", training)
    scaled = fit_model("time_scaled", training)
    adjusted = fit_model("market_twap", training)
    return [("market", []), ("market_twap", adjusted), ("original", original),
            ("time_scaled", scaled), ("market_blend", scaled)]


def pick_model(training, confirmation):
    """Choose a probability forecast for the directional comparison."""

    def quality(candidate):
        kind, weights = candidate
        scores = [(model_probability(kind, weights, row.features), row.outcome) for row in confirmation]
        error = sum((score - target) ** 2 for score, target in scores)
        misses = sum(score == .5 or (score > .5) != bool(target) for score, target in scores)
        return error, misses

    candidates = model_candidates(training)
    original = next(weights for kind, weights in candidates if kind == "original")
    return min(candidates, key=quality), original
