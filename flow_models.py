"""Research-only alternatives for the Gate BTC event, independent of wallet routing."""

import json
import math
from dataclasses import dataclass

from . import spot_flow
from .gate_congestion import TARGET_GAP_BP
from .gate_twap import PERIOD, TWAP_WINDOW

VERSION = "twap-state-tree-v1"
STEP = 30
MARKS = tuple(range(TWAP_WINDOW, PERIOD - TWAP_WINDOW + 1, STEP))
MIN_LEAF = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_flow_challengers (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL,
    at INTEGER NOT NULL CHECK(at-start BETWEEN 60 AND 239),
    trained_through INTEGER NOT NULL CHECK(trained_through < at),
    markov REAL NOT NULL CHECK(markov BETWEEN 0 AND 1), markov_side TEXT,
    tree REAL NOT NULL CHECK(tree BETWEEN 0 AND 1), tree_side TEXT,
    PRIMARY KEY(version,start,at)
);
"""


def gap_bp(twap, target):
    return 1e4 * math.log(float(twap) / float(target))


def state(gap):
    # Use the same near-target band as the congestion check.
    return 0 if gap < -TARGET_GAP_BP else 2 if gap > TARGET_GAP_BP else 1


def states(start, target, path):
    """Only the last observation at or before each checkpoint, never a later tick."""
    idx = 0
    for mark in MARKS:
        end = start + mark
        while idx < len(path) and path[idx][0] <= end:
            idx += 1
        if idx and path[idx-1][0] >= end - 10:
            yield state(gap_bp(path[idx-1][1], target))
        else:
            yield None


def chain(paths):
    """Estimate time-specific transition matrices, then propagate from expiry backwards."""
    # One pseudo-count per destination. A missing checkpoint breaks both edges.
    counts = [[[1, 1, 1] for _ in range(3)] for _ in MARKS[:-1]]
    terminal = [[1, 1] for _ in range(3)]
    for seq, up in paths:
        for matrix, a, b in zip(counts, seq[:-1], seq[1:], strict=True):
            if a is not None and b is not None:
                matrix[a][b] += 1
        if seq[-1] is not None:
            terminal[seq[-1]][int(up)] += 1
    prob = [tuple(y / (n + y) for n, y in terminal)]
    for matrix in reversed(counts):
        prob.append(tuple(sum(n * p for n, p in zip(row, prob[-1])) / sum(row) for row in matrix))
    return tuple(reversed(prob))


def transition_up(probabilities, elapsed, gap):
    i, rem = divmod(elapsed - MARKS[0], STEP)
    s = state(gap)
    # Interpolate the *fitted* probabilities, never the current round's future prices.
    return ((STEP-rem)*probabilities[i][s] + rem*probabilities[i+1][s]) / STEP


def tree_features(flow, up, gap):
    gate, okx, gm, om, spread = spot_flow.features(flow)
    momentum = (gm + om) / 2
    # Negative values here mean the spot move is back towards the target.
    return (up, gap, momentum, gate, okx, spread, gap * momentum)


@dataclass(frozen=True)
class Node:
    correction: float
    count: int
    split: tuple = ()

    def predict(self, x):
        if not self.split:
            return self.correction
        feature, threshold, left, right = self.split
        return (left if x[feature] <= threshold else right).predict(x)


def fit_tree(samples, depth=2):
    """CART on the raw TWAP probability residual. Shrink small leaves toward zero."""
    n = len(samples)
    total = sum(y for x, y in samples)
    leaf = Node(total / (n + MIN_LEAF), n)
    if not depth or n < 2 * MIN_LEAF:
        return leaf
    best, split = 0., None
    for j in range(len(samples[0][0])):
        ordered = sorted(samples, key=lambda pair: pair[0][j])
        subtotal = 0.
        for i, (x, residual) in enumerate(ordered, 1):
            subtotal += residual
            if min(i, n-i) < MIN_LEAF or x[j] == ordered[i][0][j]:
                continue
            gain = subtotal**2 / i + (total-subtotal)**2 / (n-i) - total**2 / n
            if gain > best + 1e-10:
                best = gain
                split = j, (x[j] + ordered[i][0][j]) / 2, ordered[:i], ordered[i:]
    if not split:
        return leaf
    j, cut, left, right = split
    return Node(leaf.correction, n, (j, cut, fit_tree(left, depth-1), fit_tree(right, depth-1)))


@dataclass(frozen=True)
class Models:
    through: int
    probabilities: tuple
    tree: Node

    def predict(self, flow, raw, q):
        elapsed = q.at - q.start
        if (q.at <= self.through or flow["at"] != q.at or flow["start"] != q.start
                or flow["received_ms"] > q.at*1000 or not MARKS[0] <= elapsed < MARKS[-1]):
            return None
        gap = gap_bp(q.twap, q.target)
        markov = transition_up(self.probabilities, elapsed, gap)
        correction = self.tree.predict(tree_features(flow, raw, gap))
        return markov, min(.99, max(.01, raw + correction))


def train(db, rows):
    if (len({r["start"] for r in rows}) < spot_flow.MIN_TRAINING
            or len({r["start"] for r in rows}) != len(rows)
            or len({r["official_outcome"] for r in rows}) != 2):
        return None
    examples, transitions = [], []
    for r in rows:
        info = db.execute("""SELECT g.target,b.payload,q.twap FROM gate_public_rounds g
            JOIN gate_public_previews b USING(event_id)
            LEFT JOIN quotes q ON q.start=g.start AND q.at=b.at AND q.source='gate-preview'
            WHERE g.event_id=? AND g.start=? AND b.at=?""",
            (r["event_id"], r["start"], r["at"])).fetchone()
        if not info:
            continue
        target, payload, fallback = info
        twap = json.loads(payload).get("observed_twap", fallback)
        if twap is None:
            continue
        path = db.execute("""SELECT at,twap FROM gate_public_quotes WHERE event_id=?
            AND at BETWEEN ? AND ? ORDER BY at""",
            (r["event_id"], r["start"]+MARKS[0]-10, r["start"]+MARKS[-1])).fetchall()
        actual = r["official_outcome"] == "Up"
        transitions.append((list(states(r["start"], target, path)), actual))
        examples.append((tree_features(r, r["up"], gap_bp(twap, target)), actual - r["up"]))
    if len(examples) < spot_flow.MIN_TRAINING:
        return None
    return Models(max(r["available_at"] for r in rows), chain(transitions), fit_tree(examples))
