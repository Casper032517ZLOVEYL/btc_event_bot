"""Gate mid-round execution replay and pre-registered forward validation."""

import json
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from itertools import groupby
from random import Random

from .gate_congestion import congestion_reader, skip_congested
from .gate_model import model_probability
from .gate_regime import classify_regime, regime_price_reader
from .gate_stake import reprice_preview
from .gate_twap import MIN_EDGE, PERIOD, TWAP_WINDOW, entry_rejection, stage_samples
from .gate_walk_forward import (
    CHECKPOINT_SECONDS, MIDDLE, PREVIEW_ROWS, TRAINING_WINDOWS, WINDOW, calibrate,
    can_calibrate, display_stats, profit_stats, sample_window,
)
from .signals import MIN_ENTRY_USDT, MIN_SAMPLES

VERSION = 1
BLIND_ROUNDS = 200
MIN_CANDIDATE_TRADES = 10
MIN_RESAMPLE_WINDOWS = 8
RULES = ("current", "skip_congestion", "avoid_countertrend")
SCENARIOS = ("at_signal", "next", "after_ten")
ARCHIVE = """
SELECT r.start, p.at, p.payload FROM gate_public_previews p
JOIN gate_public_rounds r USING (event_id)
WHERE p.at-r.start BETWEEN ? AND ? ORDER BY r.start, p.at
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_blind_run (
    version INTEGER PRIMARY KEY,
    frozen_at INTEGER NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    selection TEXT NOT NULL,
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_blind_checkpoints (
    version INTEGER NOT NULL REFERENCES gate_blind_run(version),
    event_id TEXT NOT NULL REFERENCES gate_public_rounds(event_id),
    start INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    at INTEGER NOT NULL,
    prediction TEXT NOT NULL,
    PRIMARY KEY (version, event_id, slot)
);
"""
BLIND_ROWS = """
SELECT c.start, c.at, c.prediction, r.official_outcome, r.settled_at
FROM gate_blind_checkpoints c JOIN gate_public_rounds r USING (event_id)
WHERE c.version=? ORDER BY c.start, c.at
"""


def decision_at(quote, up, congestion, regime, limits):
    side = "up" if up > .5 else "down"
    confidence = up if side == "up" else 1 - up
    cutoff, cap = limits[side]
    if skip_congested(congestion, up) or entry_rejection(quote, side, confidence, cutoff, cap):
        return None
    return {
        "side": side, "confidence": confidence, "cap": cap,
        "payout": str(quote.payout(side)), "congestion": congestion,
        "countertrend": regime[0] == "trend" and side != regime[1],
    }


def permits(rule, signal):
    return signal and (rule != "skip_congestion" or signal["congestion"] != "compressed") and (
        rule != "avoid_countertrend" or not signal["countertrend"]
    )


def summarize_candidates(rows, books):
    return {rule: scenarios(by_rule(rows, rule), books)["after_ten"] for rule in RULES}


def next_execution(books, start, at, signal, minimum, maximum):
    if at + minimum > start + MIDDLE.last:
        return None, "expired"
    index = bisect_left(books, at + minimum, key=lambda book: book[0])
    if index == len(books) or books[index][0] > at + maximum:
        return None, "missing"
    book_at, payload = books[index]
    priced = reprice_preview(payload, Decimal(MIN_ENTRY_USDT))
    side = signal["side"]
    if priced is None:
        return None, "missing"
    payout, available = priced[side]
    if not available:
        return None, "depth"
    # The direction and probability stay fixed. The updated book gets the same price limit.
    payout = Decimal(payout)
    breakeven = float(Decimal(MIN_ENTRY_USDT) / payout)
    if breakeven > signal["cap"] or signal["confidence"] <= breakeven + MIN_EDGE:
        return None, "price"
    return (book_at, payout), None


def scenarios(entries, books):
    trades = {name: [] for name in SCENARIOS}
    skipped = {name: Counter() for name in SCENARIOS}
    matched_baseline = Counter()
    for start, at, actual, signal in entries:
        won = signal["side"] == actual
        captured = (at, Decimal(signal["payout"]))
        baseline_net = (captured[1] if won else Decimal(0)) - MIN_ENTRY_USDT
        for name, result in (
            ("at_signal", (captured, None)),
            ("next", next_execution(books.get(start, ()), start, at, signal, 1, 10)),
            ("after_ten", next_execution(books.get(start, ()), start, at, signal, 10, 20)),
        ):
            execution, reason = result
            if execution is None:
                skipped[name][reason] += 1
                continue
            execution_at, payout = execution
            trades[name].append((execution_at, won, (payout if won else Decimal(0)) - MIN_ENTRY_USDT))
            matched_baseline[name] += baseline_net
    return {name: {**display_stats(profit_stats(sorted(trades[name]))), "skips": dict(skipped[name]),
                   "matched_change": float(sum(trade[2] for trade in trades[name]) - matched_baseline[name])
                   if trades[name] else None} for name in SCENARIOS}


def examples(rows, checkpoints, kind, weights, limits, price_at):
    for row in rows:
        for sample in checkpoints[row.quote.start]:
            quote = sample.quote
            up = model_probability(kind, weights, sample.features)
            signal = decision_at(quote, up, sample.congestion, ("unknown", None), limits)
            if signal:
                regime, direction = classify_regime(quote, price_at)
                signal["countertrend"] = regime == "trend" and signal["side"] != direction
            yield quote.start, quote.at, row.actual, signal, up, quote.market_up


def by_rule(rows, rule):
    seen = set()
    for start, at, actual, signal, *_ in rows:
        if start not in seen and permits(rule, signal):
            seen.add(start)
            yield start, at, actual, signal


def probability_summary(rows):
    first = {}
    for start, _, actual, _, model, market in rows:
        if actual:
            first.setdefault(start, (actual == "up", model, market))
    count = len(first)
    result = {"rounds": count, "model_brier": None, "market_brier": None}
    if count:
        for index, key in ((1, "model_brier"), (2, "market_brier")):
            result[key] = round(sum((row[index] - row[0]) ** 2 for row in first.values()) / count, 6)
    return result


def completed_windows(first, checkpoints, price_at, now):
    if not first:
        return [], []
    selected = []
    window_rows = []
    starts = [row.quote.start for row in first]
    for start in range(starts[0] + (TRAINING_WINDOWS + 1) * WINDOW, int(now) - WINDOW + 1, WINDOW):
        train, calibration, quoted, test = sample_window(first, starts, start, start + WINDOW, now)
        if not can_calibrate(train, calibration) or len(test) < MIN_SAMPLES or len(test) != len(quoted):
            continue
        kind, weights, limits, *_ = calibrate(train, calibration)
        rows = list(examples(test, checkpoints, kind, weights, limits, price_at))
        selected.extend(rows)
        window_rows.append(rows)
    return selected, window_rows


def window_stability(windows, books):
    # Keep trades within a six-hour window together, including windows with zero fills.
    net = [scenarios(by_rule(rows, "current"), books)["after_ten"]["net"] for rows in windows]
    result = {"windows": len(net), "min_windows": MIN_RESAMPLE_WINDOWS, "profitable": sum(x > 0 for x in net),
              "without_best": round(sum(net) - max(net), 2) if len(net) > 1 else None, "interval": None}
    if len(net) >= MIN_RESAMPLE_WINDOWS:
        rng = Random(42)
        totals = sorted(sum(rng.choices(net, k=len(net))) for _ in range(2000))
        result["interval"] = [round(totals[49], 2), round(totals[1949], 2)]
    return result


def causal_audit(db, samples, congestion_at, first, now):
    # Compare actual feature generation with a database view truncated at each recent decision.
    checked_samples = samples[-12:]
    mismatches = 0
    for sample in checked_samples:
        at, start = sample.quote.at, sample.quote.start
        prefix = db.execute(f"SELECT * FROM ({PREVIEW_ROWS.strip()}) WHERE start=? AND at<=? ORDER BY at",
                            (str(MIN_ENTRY_USDT), MIDDLE.last, start, at))
        short = stage_samples(prefix, congestion_at=congestion_at, middle_interval=CHECKPOINT_SECONDS)[MIDDLE.key]
        if not short or (short[-1].features, short[-1].congestion) != (sample.features, sample.congestion):
            mismatches += 1

    # A flipped or late test outcome must never affect a frozen fit.
    boundary = int(now) // PERIOD * PERIOD
    starts = [row.quote.start for row in first]
    train, calibration, _, _ = sample_window(first, starts, boundary, boundary + WINDOW, now)
    rule_check = None
    if can_calibrate(train, calibration):
        later = [row if row.settled_at is not None and row.settled_at < boundary
                 else replace(row, actual="down" if row.actual == "up" else "up", settled_at=boundary)
                 for row in first]
        before_train, before_calibration, *_ = sample_window(later, starts, boundary, boundary + WINDOW, now)
        rule_check = calibrate(train, calibration)[:3] == calibrate(before_train, before_calibration)[:3]
    return {"checked": len(checked_samples), "mismatches": mismatches, "frozen_rules_match": rule_check}


class GateResearch:
    def __init__(self, history):
        self.history = history
        self._run = None
        with closing(history.connect()) as db:
            db.executescript(SCHEMA)
            row = db.execute("SELECT * FROM gate_blind_run WHERE version=?", (VERSION,)).fetchone()
            self._run = dict(row) if row is not None else None

    def prepare(self, first, checkpoints, books, price_at, now):
        if self._run is not None:
            return
        with closing(self.history.connect()) as db, db:
            existing = db.execute("SELECT * FROM gate_blind_run WHERE version=?", (VERSION,)).fetchone()
            if existing is not None:
                self._run = dict(existing)
                return
            boundary = int(now) // PERIOD * PERIOD
            starts = [row.quote.start for row in first]
            training, validation, *_ = sample_window(first, starts, boundary, boundary + WINDOW, now)
            if not can_calibrate(training, validation):
                return
            kind, weights, limits, *_ = calibrate(training, validation)
            historical = list(examples(validation, checkpoints, kind, weights, limits, price_at))
            candidates = summarize_candidates(historical, books)
            baseline = candidates["current"]
            selection = max(
                (rule for rule in RULES if rule == "current" or
                 (candidates[rule]["trades"] >= MIN_CANDIDATE_TRADES and candidates[rule]["net"] > baseline["net"])),
                key=lambda rule: (candidates[rule]["net"], -candidates[rule]["drawdown"], rule == "current"),
            )
            plan = {"kind": kind, "weights": weights, "limits": limits, "candidates": candidates,
                    "training": len(training), "calibration": len(validation)}
            # The first round is strictly after freezing. A restart uses this same version and window.
            frozen_at = int(time.time())
            start = (frozen_at // PERIOD + 1) * PERIOD
            db.execute("INSERT OR IGNORE INTO gate_blind_run VALUES (?, ?, ?, ?, ?, ?)",
                       (VERSION, frozen_at, start, start + PERIOD * BLIND_ROUNDS, selection,
                        json.dumps(plan, allow_nan=False)))
            self._run = dict(db.execute("SELECT * FROM gate_blind_run WHERE version=?", (VERSION,)).fetchone())

    def record(self, db, event_id, quote):
        run = self._run
        if (run is None or not run["start"] <= quote.start < run["end"] or quote.stage != MIDDLE
                or not (quote.up_available or quote.down_available)):
            return
        slot = (quote.at - quote.start - MIDDLE.first) // CHECKPOINT_SECONDS
        if db.execute("SELECT 1 FROM gate_blind_checkpoints WHERE version=? AND event_id=? AND slot=?",
                      (VERSION, event_id, slot)).fetchone():
            return
        prior = db.execute("""SELECT twap FROM quotes WHERE start=? AND at>=? AND at<? AND source='gate-preview'
                             ORDER BY at LIMIT 1""", (quote.start, quote.at - TWAP_WINDOW, quote.at)).fetchone()
        prior_quote = replace(quote, twap=Decimal(prior[0])) if prior else None
        plan = json.loads(run["plan"])
        up = model_probability(plan["kind"], plan["weights"], quote.features(prior_quote))
        signal = decision_at(quote, up, congestion_reader(db)(quote),
                             classify_regime(quote, regime_price_reader(db)), plan["limits"])
        prediction = {"signal": signal, "model_up": up, "market_up": quote.market_up}
        db.execute("INSERT OR IGNORE INTO gate_blind_checkpoints VALUES (?, ?, ?, ?, ?, ?)",
                   (VERSION, event_id, quote.start, slot, quote.at, json.dumps(prediction, allow_nan=False)))

    def blind_report(self, db, books, now):
        run = self._run
        if run is None:
            return {"status": "waiting", "target_rounds": BLIND_ROUNDS}
        rows = []
        observed, settled = set(), set()
        for row in db.execute(BLIND_ROWS, (VERSION,)):
            prediction = json.loads(row["prediction"])
            start = row["start"]
            observed.add(start)
            if (row["official_outcome"] in ("Up", "Down") and row["settled_at"] is not None
                    and start + PERIOD <= row["settled_at"] <= now):
                settled.add(start)
                rows.append((start, row["at"], row["official_outcome"].lower(), prediction["signal"],
                             prediction["model_up"], prediction["market_up"]))
        elapsed = min(BLIND_ROUNDS, max(0, (int(now) - run["start"]) // PERIOD))
        status = ("scheduled" if now < run["start"] else "running" if now < run["end"]
                  else "settling" if observed - settled else "completed")
        return {"status": status, "version": VERSION, "start": run["start"], "end": run["end"],
                "selection": run["selection"], "target_rounds": BLIND_ROUNDS, "elapsed": elapsed,
                "observed": len(observed), "paired": len(settled), "pending": len(observed - settled),
                "missing": max(0, elapsed - sum(start + PERIOD <= now for start in observed)),
                "probability": probability_summary(rows),
                "current": scenarios(by_rule(rows, "current"), books),
                "candidate": scenarios(by_rule(rows, run["selection"]), books),
                "comparisons": summarize_candidates(rows, books)}

    def analyze(self, db, now, samples, congestion_at):
        raw_book_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='gate_public_previews'").fetchone()
        books = defaultdict(list)
        if raw_book_table:
            for row in db.execute(ARCHIVE, (MIDDLE.first, MIDDLE.last)):
                books[row["start"]].append((row["at"], row["payload"]))
        checkpoints = {start: tuple(group) for start, group in groupby(samples, key=lambda row: row.quote.start)}
        first = [group[0] for group in checkpoints.values()]
        price_at = regime_price_reader(db)
        history, windows = completed_windows(first, checkpoints, price_at, now)
        self.prepare(first, checkpoints, books, price_at, now)
        return {"stake": MIN_ENTRY_USDT, "windows": len(windows), "probability": probability_summary(history),
                "execution": scenarios(by_rule(history, "current"), books),
                "filters": summarize_candidates(history, books),
                "stability": window_stability(windows, books),
                "audit": causal_audit(db, samples, congestion_at, first, now),
                "blind": self.blind_report(db, books, now)}
