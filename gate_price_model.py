"""Directional probability from Gate BTC TWAP observations and past official results."""

import math
from dataclasses import dataclass
from itertools import groupby
from statistics import median

from .gate_twap import PERIOD, TWAP_WINDOW
from .signals import Example, clamp_unit, fit, probability

VERSION = "twap-price-v2"
HISTORY = 288
MIN_HISTORY = 200
MINUTE_MARKS = (60, 120, 180)
TRAINING = """
SELECT g.start, g.event_id, g.target, g.settlement, g.settled_at, g.official_outcome
FROM gate_public_rounds g
WHERE g.final_price_verified=1 AND g.official_outcome IN ('Up','Down')
  AND g.settlement IS NOT NULL AND g.settled_at >= g.start + 300 AND g.settled_at < ?
ORDER BY g.start DESC
"""


def price_features(start, at, target, current, path, volatility):
    """Only the as-of TWAP and earlier observations of this event enter the features."""
    elapsed = at - start
    if not TWAP_WINDOW <= elapsed < PERIOD - TWAP_WINDOW:
        return None
    if not all(math.isfinite(x) and x > 0 for x in (target, current, volatility)):
        return None
    previous = [(t, price) for t, price in path if max(start, at - 60) <= t < at]
    if not previous or previous[0][0] > at - 45:
        return None
    recent = previous + [(at, current)]
    if any(not math.isfinite(p) or p <= 0 for _, p in previous):
        return None
    if any(not 0 < b[0] - a[0] <= 20 for a, b in zip(recent, recent[1:])):
        return None
    # A trailing 60s mean lags the underlying. Use two slopes to estimate
    # the recent move, normalizing irregular sample intervals by elapsed time.
    denom = volatility * math.sqrt((PERIOD - elapsed) / PERIOD)

    def slope(seconds):
        t, price = next((t, p) for t, p in reversed(previous) if t <= at - seconds)
        return math.log(current / price) * 30 / (at - t) / denom

    return (clamp_unit(2 * math.log(current / target) / denom),
            clamp_unit(slope(12)), clamp_unit(slope(30)))


def scale(returns):
    # Robust scale in log-price units. A floor prevents near-flat windows from exploding.
    return max(0.0003, 1.4826 * median(returns[-24:]))


@dataclass(frozen=True)
class PriceModel:
    through: int
    volatility: float
    weights: tuple

    def predict(self, start, at, target, current, path):
        if self.through >= at:
            return None
        values = price_features(start, at, target, current, path, self.volatility)
        return probability(self.weights, values) if values is not None else None


def training_examples(rounds, paths):
    prior = []
    for row in rounds:
        start = row["start"]
        target = float(row["target"])
        observed = paths.get(row["event_id"], ())
        past = [move for settled, move in prior if settled < start + MINUTE_MARKS[0]]
        if len(past) >= 12:
            volatility = scale(past)
            samples = []
            for mark in MINUTE_MARKS:
                tick = next(((t, price) for t, price in observed if mark <= t - start < mark + 20), None)
                if tick is None:
                    continue
                at, current = tick
                x = price_features(start, at, target, current, observed, volatility)
                if x is not None:
                    samples.append(Example(at, x, float(row["official_outcome"] == "Up")))
            if samples:
                yield row["settled_at"], samples
        prior.append((row["settled_at"], abs(math.log(float(row["settlement"]) / target))))


def fit_price_model(rounds, examples, before):
    recent = [samples for settled, samples in examples if settled < before][-HISTORY:]
    if len(recent) < MIN_HISTORY:
        return None
    available = [r for r in rounds if r["settled_at"] < before]
    returns = [abs(math.log(float(r["settlement"]) / float(r["target"]))) for r in available[-24:]]
    training = [sample for group in recent for sample in group]
    if len(returns) < 12 or len({sample.outcome for sample in training}) < 2:
        return None
    # Reversing every log return must reverse the prediction. A fitted
    # intercept would otherwise learn the last day's directional bias.
    return PriceModel(max(r["settled_at"] for r in available), scale(returns), tuple(fit(training, intercept=False)))


def paths_since(db, start, before):
    data = db.execute("""SELECT event_id, at, twap FROM gate_public_quotes
                         WHERE at >= ? AND at < ? ORDER BY event_id,at""", (start, before))
    return {event_id: [(at, float(twap)) for _, at, twap in rows]
            for event_id, rows in groupby(data, key=lambda r: r[0])}


def train_price_model(db, before):
    rounds = list(db.execute(TRAINING + " LIMIT ?", (before, HISTORY + 96)))[::-1]
    if len(rounds) < MIN_HISTORY:
        return None
    paths = paths_since(db, rounds[0]["start"], before)
    return fit_price_model(rounds, training_examples(rounds, paths), before)


def predict_quote(db, model, event_id, quote):
    path = db.execute(
        """SELECT at,twap FROM gate_public_quotes
           WHERE event_id=? AND at>=? AND at<? ORDER BY at""",
        (event_id, quote.at - TWAP_WINDOW, quote.at),
    )
    return model.predict(quote.start, quote.at, float(quote.target), float(quote.twap),
                         [(at, float(twap)) for at, twap in path])
