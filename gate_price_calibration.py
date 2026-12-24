"""Calibrate Gate TWAP forecasts on past, out-of-sample predictions only."""

import math
from dataclasses import dataclass
from itertools import groupby

from .gate_price_model import HISTORY, VERSION as PRICE_VERSION

VERSION = PRICE_VERSION + "-cal1"
MIN_ROUNDS = 200
MIN_CANDIDATES = 80


def logit(p):
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-max(-30, min(30, x))))


def slope(samples, prior, lower, upper):
    """One penalized logistic coefficient with a fixed offset per observation."""
    weight = prior
    for _ in range(12):
        gradient = 4 * (weight - prior)
        curvature = 4.0
        for offset, x, actual in samples:
            p = sigmoid(offset + weight * x)
            gradient += (p - actual) * x
            curvature += p * (1 - p) * x * x
        updated = min(upper, max(lower, weight - gradient / curvature))
        if abs(updated - weight) < 1e-8:
            return updated
        weight = updated
    return weight


@dataclass(frozen=True)
class Calibration:
    through: int
    rounds: int
    candidates: int
    temperature_inverse: float
    edge_weight: float

    def direction(self, raw):
        # Only the price model enters the directional forecast.
        return sigmoid(self.temperature_inverse * logit(raw))

    def entry_confidence(self, raw, market):
        # The book can reduce confidence for execution, never flip the signal
        # or raise confidence above either independent forecast.
        if raw == .5:
            return .5
        p, m = (raw, market) if raw > .5 else (1 - raw, 1 - market)
        price = self.direction(p)
        anchor = logit(m)
        conservative = sigmoid(anchor + self.edge_weight * (logit(p) - anchor))
        return min(p, price, conservative)


def observations(rows):
    """Chronological predictions. Each round supplies at most one row per fit."""
    for start, group in groupby(rows, key=lambda r: r["start"]):
        records = list(group)
        first = records[0]
        candidate = next((r for r in records if r["eligible_side"]), None)
        yield (start, first["settled_at"], first["official_outcome"] == "Up",
               first["up"], candidate["up"] if candidate else None,
               candidate["market"] if candidate else None)


def fit_calibration(history, before):
    past = [r for r in history if r[1] < before][-HISTORY:]
    if len(past) < MIN_ROUNDS or len({r[2] for r in past}) < 2:
        return None
    outcomes, candidates = [], []
    for _, _, actual, first, raw, market in past:
        outcomes.append((0., logit(first), actual))
        if raw is not None:
            anchor = logit(market)
            candidates.append((anchor, logit(raw) - anchor, actual))
    if len(candidates) < MIN_CANDIDATES:
        return None
    return Calibration(max(r[1] for r in past), len(past), len(candidates),
                       slope(outcomes, 1., .5, 2.), slope(candidates, 0., 0., 1.))


def training_history(db, seed, shadow_version, before):
    # Resolve labels from Gate again. The seed stores predictions only.
    import json

    history = {}
    if seed.exists():
        data = json.loads(seed.read_text())
        if data["version"] == PRICE_VERSION:
            verified = {(r["start"], r["event_id"]): r for r in db.execute(
                """SELECT start,event_id,settled_at,official_outcome FROM gate_public_rounds
                   WHERE final_price_verified=1 AND settlement IS NOT NULL
                     AND official_outcome IN ('Up','Down')
                     AND settled_at>=start+300 AND settled_at<?""", (before,))}
            for rec in data["rows"]:
                start = rec["start"]
                row = verified.get((start, rec["event_id"]))
                at, first = rec["first"]
                if not row or not rec["through"] < start + 60 <= at < start + 240 or not 0 < first < 1:
                    continue
                raw = market = None
                if rec["entry"]:
                    trigger, raw, market = rec["entry"]
                    if not at <= trigger < start + 240 or not (0 < raw < 1 and 0 < market < 1):
                        continue
                history[start] = (start, row["settled_at"], row["official_outcome"] == "Up",
                                  first, raw, market)
    live = db.execute(
        """SELECT p.start,p.up,p.eligible_side,s.market,g.settled_at,g.official_outcome
           FROM gate_price_forecasts p JOIN gate_shadow s USING(start,event_id,at)
           JOIN gate_public_rounds g USING(start,event_id)
           WHERE p.version=? AND s.version=? AND g.final_price_verified=1
             AND g.settlement IS NOT NULL AND p.trained_through<p.at AND s.trained_through<s.at
             AND p.at-p.start BETWEEN 60 AND 239 AND g.official_outcome IN ('Up','Down')
             AND g.settled_at>=g.start+300 AND g.settled_at<? ORDER BY p.start,p.at""",
        (PRICE_VERSION, shadow_version, before))
    for sample in observations(live):
        history[sample[0]] = sample
    return sorted(history.values())
