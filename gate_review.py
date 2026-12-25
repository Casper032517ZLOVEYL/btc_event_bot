"""Review each Gate contract with only the information available at its sample time."""

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from itertools import groupby
from multiprocessing import get_context
from threading import Lock

from .gate_congestion import congestion_reader, congestion_review
from .gate_model import fit_model, model_probability, pick_model
from .gate_regime import audit_regimes, regime_review
from .gate_twap import LOCAL_ZONE, MODEL_STAGES, QUOTE_ROWS, Quote, stage_samples
from .signals import MIN_ENTRY_USDT, Example, fit, probability

WARMUP = 40
REFIT_EVERY = 10
SELECTION_ROUNDS = 20
PAGE_SIZE = 20
LATE_OPEN_SECONDS = range(45, 55)
CACHE_VERSION = 1
# Freeze the first future round before comparing the delayed rule on new outcomes.
OPEN_TRIAL_START = int(datetime(2026, 12, 9, 1, 30, tzinfo=LOCAL_ZONE).timestamp())


def review_stage(samples, *, cache=None):
    confirmed = sorted((sample for sample in samples if sample.settled_at is not None and sample.actual is not None),
                       key=lambda sample: (sample.settled_at, sample.quote.at))
    training = []
    fitted = -REFIT_EVERY
    weights = None
    original = None
    kind = "original"
    outcomes = set()
    rows = []
    totals = {method: {"hits": 0, "samples": 0} for method in ("model", "market")}
    comparison = {"samples": 0, "model_hits": 0, "original_hits": 0}
    for sample in samples:
        quote = sample.quote
        while len(training) < len(confirmed) and confirmed[len(training)].settled_at < quote.at:
            prior = confirmed[len(training)]
            actual = float(prior.actual == "up")
            outcomes.add(actual)
            training.append(Example(prior.quote.at, prior.features, actual))
        if len(training) >= WARMUP and len(outcomes) == 2 and len(training) - fitted >= REFIT_EVERY:
            fitted = len(training)
            # Reuse only identical point-in-time training sets. Label corrections,
            # late settlements and changed features invalidate the affected fits.
            key = (quote.stage.key, fitted)
            signature = tuple((ex, row.settled_at) for ex, row in zip(training, confirmed))
            cached = cache.get(key) if cache is not None else None
            if cached is not None and cached[0] == signature:
                _, kind, weights, original = cached
            else:
                original = fit(training)
                weights = original
                kind = "original"
                if quote.stage.key == "middle" and fitted >= WARMUP + SELECTION_ROUNDS:
                    prior_rounds = sorted(confirmed[:fitted], key=lambda row: row.quote.at)
                    selection = prior_rounds[-SELECTION_ROUNDS:]
                    known = [row for row in prior_rounds[:-SELECTION_ROUNDS] if row.settled_at < selection[0].quote.at]
                    if len(known) >= WARMUP and len({row.actual for row in known}) == 2:
                        earlier, recent = [[Example(row.quote.at, row.features, float(row.actual == "up")) for row in part]
                                           for part in (known, selection)]
                        (kind, _), _ = pick_model(earlier, recent)
                        if kind != "original":
                            weights = fit_model(kind, training)
                if cache is not None:
                    cache[key] = signature, kind, weights, original
        method = "model" if weights is not None else "market"
        up = model_probability(kind, weights, sample.features) if weights is not None else quote.market_up
        side = "up" if up > 0.5 else "down" if up < 0.5 else None
        hit = side == sample.actual if side is not None and sample.actual is not None else None
        total = totals[method]
        if hit is not None:
            total["samples"] += 1
            total["hits"] += int(hit)
        if weights is not None and sample.actual is not None:
            baseline = probability(original, sample.features)
            comparison["samples"] += 1
            comparison["model_hits"] += int(bool(hit))
            comparison["original_hits"] += int(baseline != .5 and (baseline > .5) == (sample.actual == "up"))
        rows.append({"start": quote.start, "at": quote.at, "method": method, "kind": kind, "up": up, "prediction": side,
                     "actual": sample.actual, "hit": hit, "hits": total["hits"], "samples": total["samples"]})
    return {"rows": rows[::-1], "totals": totals, "comparison": comparison}


def opening_comparison(rows, predictions, trial_start=OPEN_TRIAL_START):
    def counts():
        return dict.fromkeys(("eligible", "samples", "first_model", "first_market", "late_market"), 0)

    model = {row["start"]: row for row in predictions if row["method"] == "model" and row["actual"]}
    history, trial = counts(), counts()
    for start, group in groupby(rows, key=lambda row: row["start"]):
        prediction = model.get(start)
        if prediction is None:
            continue
        previews = (row for row in group if row["source"] == "gate-preview" and row["cost"] == str(MIN_ENTRY_USDT))
        first = next(previews, None)
        if (first is None or first["at"] != prediction["at"] or not first["official_outcome"]
                or first["settled_at"] is None):
            continue
        result = trial if start >= trial_start else history
        result["eligible"] += 1
        if first["at"] - start >= LATE_OPEN_SECONDS.start:
            continue
        delayed = next((row for row in previews if row["at"] - start in LATE_OPEN_SECONDS), None)
        if delayed is None:
            continue
        actual = first["official_outcome"]
        result["samples"] += 1
        result["first_model"] += int(prediction["prediction"] == actual)
        for key, row in (("first_market", first), ("late_market", delayed)):
            up = Quote.from_row(row).market_up
            result[key] += int(up != 0.5 and ("up" if up > 0.5 else "down") == actual)
    return {"history": history, "trial": trial, "trial_start": trial_start,
            "late_window": [LATE_OPEN_SECONDS.start, LATE_OPEN_SECONDS.stop - 1]}


class GateReview:
    def __init__(self, history):
        self.history = history
        self._rows = None
        self.loaded = False
        self.cached = False
        self._fits = {}
        self._results = {stage.key: review_stage([]) for stage in MODEL_STAGES}
        self._opening = opening_comparison([], [])
        self._regimes = regime_review([], [], set(), None)
        self._congestion = congestion_review([], [], set())
        self._lock = Lock()
        self.error = None
        self._load_cache()

    def _cache_file(self):
        path = getattr(self.history, "path", None)
        return path.with_suffix(".review-cache.json") if path is not None else None

    def _load_cache(self):
        path = self._cache_file()
        if path is None:
            return
        try:
            payload = json.loads(path.read_text())
            if payload.get("version") != CACHE_VERSION:
                return
            results = payload["results"]
            if not isinstance(results, dict) or set(results) != {stage.key for stage in MODEL_STAGES}:
                return
            self._results = results
            self._opening = payload["opening"]
            self._regimes = payload["regimes"]
            self._congestion = payload["congestion"]
            self.loaded = True
            self.cached = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return

    def _save_cache(self):
        path = self._cache_file()
        if path is None:
            return
        with self._lock:
            payload = {"version": CACHE_VERSION, "saved_at": int(time.time()),
                       "results": self._results, "opening": self._opening,
                       "regimes": self._regimes, "congestion": self._congestion}
        try:
            temp = path.with_suffix(path.suffix + ".tmp")
            temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            os.replace(temp, path)
        except (OSError, TypeError, ValueError):
            try:
                temp.unlink()
            except (OSError, UnboundLocalError):
                pass

    def refresh(self):
        with closing(self.history.connect()) as db:
            db.execute("BEGIN")
            rows = db.execute(QUOTE_ROWS + " ORDER BY quotes.start, quotes.at").fetchall()
            if rows != self._rows:
                stages = stage_samples(rows, congestion_at=congestion_reader(db))
                results = {key: review_stage(data, cache=self._fits) for key, data in stages.items()}
                opening = opening_comparison(rows, results["open"]["rows"])
                official = {row["start"] for row in rows if row["official_outcome"] and row["settled_at"] is not None}
                regimes = audit_regimes(db, stages["middle"], results["middle"]["rows"], official)
                congestion = congestion_review(stages["middle"], results["middle"]["rows"], official)
                with self._lock:
                    self._results = results
                    self._opening = opening
                    self._regimes = regimes
                    self._congestion = congestion
                    self._rows = rows
        with self._lock:
            self.error = None

    def state(self, stage, page):
        with self._lock:
            review = self._results[stage]
            rows = review["rows"]
            pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, pages)
            first = (page - 1) * PAGE_SIZE
            return {"stage": stage, "page": page, "pages": pages, "ready": self.loaded,
                    "cached": self.cached,
                    "rows": rows[first:first + PAGE_SIZE],
                    "totals": review["totals"], "comparison": review["comparison"], "error": self.error,
                    "opening": self._opening if stage == "open" else None,
                    "regimes": self._regimes if stage == "middle" else None,
                    "congestion": self._congestion if stage == "middle" else None}

    def run(self, stop):
        # Start a separate interpreter so the CPU-bound historical refits cannot
        # starve live HTTP requests. The child owns all its SQLite connections.
        ctx = get_context("spawn")
        while not stop.is_set():
            parent, child = ctx.Pipe()
            worker = ctx.Process(target=_review_worker, args=(self.history, child), daemon=True)
            worker.start()
            child.close()
            try:
                while not stop.is_set():
                    if parent.poll(0.5):
                        error, snapshot = parent.recv()
                        saved = False
                        with self._lock:
                            self.error = error
                            if snapshot is not None:
                                self._results, self._opening, self._regimes, self._congestion = snapshot
                                self.loaded = True
                                self.cached = False
                                saved = True
                        if saved:
                            self._save_cache()
            except (EOFError, OSError):
                with self._lock:
                    self.error = "复盘进程正在重启"
            finally:
                parent.close()
                if worker.is_alive():
                    worker.terminate()
                worker.join()
            stop.wait(5)


def _review_worker(history, channel):
    review = GateReview(history)
    with channel:
        while not channel.poll():
            prior = review._results
            try:
                review.refresh()
                snapshot = None if prior is review._results else (
                    review._results, review._opening, review._regimes, review._congestion
                )
                channel.send((None, snapshot))
            except (sqlite3.Error, ValueError) as exc:
                channel.send((str(exc), None))
            except (BrokenPipeError, EOFError):
                return
            if channel.poll(8):
                return
