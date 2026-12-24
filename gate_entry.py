"""Stage-specific calibration and a bounded second attempt in the Gate paper wallet."""

import json
from dataclasses import dataclass
from itertools import groupby

from .gate_price_calibration import logit, sigmoid
from .gate_price_model import HISTORY, MIN_HISTORY, VERSION as PRICE_VERSION

VERSION = PRICE_VERSION + "-stage1"
MIN_STAGE = 60
PENALTY = 16.0
ATTEMPTS = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_stage_forecasts (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL,
    at INTEGER NOT NULL CHECK(at-start BETWEEN 60 AND 239),
    through INTEGER NOT NULL CHECK(through<at), samples INTEGER NOT NULL,
    market_slope REAL NOT NULL, residual_slope REAL NOT NULL,
    confidence REAL CHECK(confidence>=0 AND confidence<=1),
    entry_side TEXT CHECK(entry_side IN ('up','down')),
    CHECK(entry_side IS NULL OR (confidence IS NOT NULL AND confidence>.5)),
    PRIMARY KEY(version,start,at)
);
"""


SCHEMA += """
CREATE TABLE IF NOT EXISTS gate_stage_validation (
    version TEXT PRIMARY KEY, since INTEGER NOT NULL, enrolled INTEGER NOT NULL,
    baseline TEXT NOT NULL, rounds INTEGER NOT NULL, min_trades INTEGER NOT NULL,
    finished INTEGER, passed INTEGER CHECK(passed IN (0,1)), report TEXT
);
"""


def aligned(raw, market, side):
    return (side == "up" and raw > 0.5 and market > 0.5) or (side == "down" and raw < 0.5 and market < 0.5)


def observation(start, settled, actual, ticks):
    """One original, pre-calibration candidate per minute and event."""
    slots = [None] * 3
    for at, raw, market, side in ticks:
        index = (at - start) // 60 - 1
        if not 0 <= index < 3 or slots[index] is not None or not aligned(raw, market, side):
            continue
        if not 0 < raw < 1 or not 0 < market < 1:
            continue
        slots[index] = (at, raw, market)
    return start, settled, actual, tuple(slots)


@dataclass(frozen=True)
class Stage:
    samples: int
    market_slope: float
    residual_slope: float

    def confidence(self, raw, market):
        anchor = logit(market)
        up = sigmoid(self.market_slope * anchor + self.residual_slope * (logit(raw) - anchor))
        # A direction disagreement can block the entry, never flip it.
        return min(raw, up) if raw > 0.5 else min(1 - raw, 1 - up)


def fit_stage(points):
    chosen = points[-HISTORY:]
    if len(chosen) < MIN_STAGE or len({p[2] for p in chosen}) < 2:
        return None
    x = [(logit(m), logit(p) - logit(m), outcome) for p, m, outcome in chosen]
    # Penalized binomial likelihood. Prior = market alone, no directional drift.
    a, b = 1.0, 0.0
    for _ in range(6):
        da, db = PENALTY * (a - 1), PENALTY * b
        aa, bb, ab = PENALTY, PENALTY, 0.0
        for u, v, y in x:
            p = sigmoid(a * u + b * v)
            w = p * (1 - p)
            da += (p - y) * u
            db += (p - y) * v
            aa += w * u * u
            ab += w * u * v
            bb += w * v * v
        det = aa * bb - ab * ab
        a -= (da * bb - db * ab) / det
        b -= (db * aa - da * ab) / det
        if abs(da) + abs(db) < 1e-9:
            break
    return Stage(len(x), a, b)


@dataclass(frozen=True)
class Calibration:
    through: int
    stages: tuple

    def at(self, start, at):
        if self.through >= at or not 60 <= at - start < 240:
            return None
        return self.stages[(at - start) // 60 - 1]


def fit(history, before):
    past = {r[0]: r for r in history if r[0] + 300 <= r[1] < before}
    if len(past) < MIN_HISTORY:
        return None
    buckets = [[], [], []]
    for start, _, actual, slots in sorted(past.values()):
        for i, tick in enumerate(slots):
            if tick is None:
                continue
            at, raw, market = tick
            if not (
                start + 60 * (i + 1) <= at < start + 60 * (i + 2)
                and 0 < market < 1
                and 0 < raw < 1
                and (raw - 0.5) * (market - 0.5) > 0
            ):
                continue
            buckets[i].append((raw, market, actual))
    return Calibration(max(r[1] for r in past.values()), tuple(fit_stage(b) for b in buckets))


def training_history(db, seed, shadow_version, before):
    """Revalidate historical labels. Live events supersede their entire seed round."""
    hist = {}
    if seed.is_file():
        data = json.loads(seed.read_text())
        if data["version"] == VERSION and data["created"] < before:
            labels = {
                (r[0], r[1]): (r[2], r[3] == "Up")
                for r in db.execute(
                    """SELECT start,event_id,settled_at,official_outcome FROM gate_public_rounds
                   WHERE final_price_verified=1 AND settlement IS NOT NULL
                     AND official_outcome IN ('Up','Down')
                     AND settled_at>=start+300 AND settled_at<?""",
                    (before,),
                )
            }
            for start, event, slots in data["rows"]:
                label = labels.get((start, event))
                if label and len(slots) == 3:
                    hist[start] = (start, *label, slots)
    live = db.execute(
        """SELECT p.start,g.settled_at,g.official_outcome,p.at,p.up,s.market,p.eligible_side
        FROM gate_price_forecasts p JOIN gate_shadow s USING(event_id,start,at)
        JOIN gate_public_rounds g USING(event_id,start)
        WHERE p.version=? AND s.version=? AND g.final_price_verified=1 AND g.settlement IS NOT NULL
          AND p.trained_through<p.at AND s.trained_through<p.at AND g.official_outcome IN ('Up','Down')
          AND p.at-p.start BETWEEN 60 AND 239 AND g.settled_at>=g.start+300 AND g.settled_at<?
        ORDER BY p.start,p.at""",
        (PRICE_VERSION, shadow_version, before),
    )
    for start, group in groupby(live, key=lambda row: row[0]):
        group = list(group)
        hist[start] = observation(start, group[0][1], group[0][2] == "Up", (r[3:] for r in group))
    return sorted(hist.values())


def candidate(stage, raw, market, side, accepts):
    if not stage or not aligned(raw, market, side):
        return None, None
    confidence = stage.confidence(raw, market)
    adjusted = confidence if side == "up" else 1 - confidence
    if confidence <= 0.5 or not accepts(adjusted, side):
        return confidence, None
    return confidence, side


def confirm(records, books, execution, attempts=ATTEMPTS):
    """Streaming rule. Only the immediate next book can confirm either attempt."""
    by_at = {r["at"]: r for r in records if r["entry_side"]}
    pending = None
    used = 0
    for at, payload in books:
        current = by_at.get(at)
        if pending:
            first, trigger = pending
            pending = None
            side = first["entry_side"]
            if current and current["entry_side"] == side:
                fill = execution(trigger, [(at, payload)], side, first["confidence"], 1)
                if fill and execution((at, payload), [], side, current["confidence"], 0):
                    return current, "确认通过"
            if used >= attempts:
                return None, "本轮两次复核均未通过"
        if current:
            pending = current, (at, payload)
            used += 1
    if pending:
        return None, f"第 {used} 次候选，等待 10 秒内紧接的盘口确认"
    if used:
        return None, "首次复核未通过，等待新的独立报价"
    return None, "等待模型与盘口同向并超过含费保本线"
