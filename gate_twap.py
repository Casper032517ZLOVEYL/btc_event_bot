"""Gate BTC 5-minute TWAP research, using only Gate quotes and reported settlements."""

import csv
import io
import json
import sqlite3
import time
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import groupby
from pathlib import Path

from .gate_congestion import congestion_reader, skip_congested
from .gate_model import model_candidates, model_probability
from .signals import CUTOFFS, DIRECTIONS, MIN_SAMPLES, TARGET, Example, accuracy, clamp_unit, fit, log_ratio

PERIOD = 300
TWAP_WINDOW = 60
MIN_ROUNDS = 200
FRESH_SECONDS = 15
MODEL_VERSION = 6
PRICE_CAPS = (0.60, 0.65, 0.70, 0.75)
MIN_EDGE = 0.02
LOCAL_ZONE = timezone(timedelta(hours=8))
COLUMNS = ("round_start", "observed_at", "target", "twap", "cost", "up_payout", "down_payout",
           "settlement_price", "settled_at")
SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    start INTEGER PRIMARY KEY,
    target TEXT NOT NULL,
    settlement TEXT,
    settled_at INTEGER,
    official_outcome TEXT,
    official_settlement TEXT
);
CREATE TABLE IF NOT EXISTS quotes (
    start INTEGER NOT NULL REFERENCES rounds(start),
    at INTEGER NOT NULL,
    twap TEXT NOT NULL,
    cost TEXT NOT NULL,
    up_payout TEXT NOT NULL,
    down_payout TEXT NOT NULL,
    source TEXT NOT NULL,
    up_available INTEGER NOT NULL DEFAULT 1,
    down_available INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (start, at)
);
CREATE TABLE IF NOT EXISTS report (id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL);
"""
QUOTE_ROWS = """
SELECT quotes.*, rounds.target, rounds.settlement, rounds.settled_at, rounds.official_outcome, rounds.official_settlement
FROM quotes JOIN rounds USING (start)
"""
RESEARCH_ROWS = QUOTE_ROWS + " WHERE coalesce(rounds.official_outcome, rounds.settlement) IS NOT NULL ORDER BY quotes.start, quotes.at"


@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    first: int
    last: int


STAGES = (
    Stage("open", "开盘首分钟", 0, 59),
    Stage("middle", "盘中", 60, PERIOD - TWAP_WINDOW - 1),
    Stage("final", "最后 60 秒", PERIOD - TWAP_WINDOW, PERIOD - 1),
)
MODEL_STAGES = STAGES[:2]
COVERAGE = """
SELECT count(DISTINCT CASE WHEN at-start BETWEEN ? AND ? THEN start END)
FROM quotes JOIN rounds USING (start) WHERE coalesce(official_outcome, settlement) IS NOT NULL
"""


def seconds(value, label):
    try:
        text = str(value).strip()
        if len(text) < 16:
            raise ValueError("missing time")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=LOCAL_ZONE)
        return int(parsed.timestamp())
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"{label}必须为 ISO 日期时间") from exc


def round_start(value):
    start = seconds(value, "开盘时间")
    if start % PERIOD:
        raise ValueError("开盘时间须对齐 Gate 的整 5 分钟轮次")
    return start


def decimal(value, label, minimum=Decimal("0.00000001")):
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError(f"{label}需要是数值") from exc
    if not amount.is_finite() or not minimum <= amount <= Decimal("100000000"):
        raise ValueError(f"{label}超出范围")
    return amount


def stored(amount):
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class Quote:
    start: int
    at: int
    target: Decimal
    twap: Decimal
    cost: Decimal
    up_payout: Decimal
    down_payout: Decimal
    source: str
    up_available: bool = True
    down_available: bool = True

    @classmethod
    def parse(cls, data, source, now):
        start = round_start(data.get("round_start"))
        remaining = data.get("remaining")
        if remaining not in (None, ""):
            text = str(remaining).strip()
            if not text.isascii() or not text.isdecimal() or len(text) > 3:
                raise ValueError("剩余时间须为 1 至 300 秒的整数")
            at = start + PERIOD - int(text)
        else:
            at = seconds(data.get("observed_at"), "报价时间")
        if not start <= at < start + PERIOD or at > now:
            raise ValueError("报价时间须位于当轮开盘与到期之间")
        return cls(
            start, at, decimal(data.get("target"), "目标价"), decimal(data.get("twap"), "当前 TWAP"),
            decimal(data.get("cost"), "总扣款", Decimal(5)),
            decimal(data.get("up_payout"), "看涨到账"), decimal(data.get("down_payout"), "看跌到账"),
            source,
        )

    @classmethod
    def from_row(cls, row):
        return cls(row["start"], row["at"], Decimal(row["target"]), Decimal(row["twap"]),
                   Decimal(row["cost"]), Decimal(row["up_payout"]), Decimal(row["down_payout"]), row["source"],
                   bool(row["up_available"]), bool(row["down_available"]))

    def payout(self, side):
        return self.up_payout if side == "up" else self.down_payout

    def available(self, side):
        return self.up_available if side == "up" else self.down_available

    @property
    def stage(self):
        return next(stage for stage in STAGES if stage.first <= self.at - self.start <= stage.last)

    @property
    def remaining(self):
        return self.start + PERIOD - self.at

    @property
    def overlap(self):
        return max(0, TWAP_WINDOW - self.remaining)

    @property
    def market_up(self):
        return float(self.down_payout / (self.up_payout + self.down_payout))

    def breakeven(self, side):
        return float(self.cost / self.payout(side))

    def features(self, prior=None):
        gap = clamp_unit(log_ratio(float(self.twap), float(self.target)) * 500)
        drift = 0.0 if prior is None else clamp_unit(log_ratio(float(self.twap), float(prior.twap)) * 500)
        return (gap, self.remaining / PERIOD, gap * self.overlap / TWAP_WINDOW,
                drift, float(prior is not None), 2 * self.market_up - 1)

    def display(self):
        return {
            "start": self.start, "end": self.start + PERIOD, "at": self.at,
            "target": stored(self.target), "twap": stored(self.twap), "source": self.source,
            "stage": self.stage.key, "overlap": self.overlap,
            "gap_bps": float((self.twap / self.target - 1) * 10000),
            "cost": stored(self.cost),
            "sides": {side: {
                "payout": stored(self.payout(side)),
                "net": stored(self.payout(side) - self.cost),
                "breakeven": self.breakeven(side),
                "available": self.available(side),
            } for side in DIRECTIONS},
        }


@dataclass(frozen=True)
class Settlement:
    start: int
    price: Decimal
    settled_at: int
    target: Decimal | None

    @classmethod
    def parse(cls, data, now, *, imported=False):
        start = round_start(data.get("round_start"))
        raw = data.get("settled_at")
        at = int(now) if not imported and not raw else seconds(raw, "结算确认时间")
        if not start + PERIOD <= at <= now:
            raise ValueError("Gate 结算确认时间须在该轮到期后，且不能晚于现在")
        target = data.get("target")
        return cls(start, decimal(data.get("settlement_price"), "Gate 最终结算价"), at,
                   decimal(target, "Gate 历史轮次目标价") if target not in (None, "") else None)


def winner(target, settlement):
    return "up" if settlement >= target else "down"


def settled_winner(row, target):
    return row["official_outcome"] or winner(target, Decimal(row["settlement"]))


class GateHistory:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {column[1] for column in db.execute("PRAGMA table_info(rounds)")}
            if "official_outcome" not in columns:
                db.execute("ALTER TABLE rounds ADD COLUMN official_outcome TEXT")
            if "official_settlement" not in columns:
                db.execute("ALTER TABLE rounds ADD COLUMN official_settlement TEXT")
            columns = {column[1] for column in db.execute("PRAGMA table_info(quotes)")}
            for name in ("up_available", "down_available"):
                if name not in columns:
                    db.execute(f"ALTER TABLE quotes ADD COLUMN {name} INTEGER NOT NULL DEFAULT 1")
            db.commit()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @staticmethod
    def _quote(db, quote):
        db.execute("INSERT OR IGNORE INTO rounds (start,target) VALUES (?,?)",
                   (quote.start, stored(quote.target)))
        existing = db.execute("SELECT target FROM rounds WHERE start = ?", (quote.start,)).fetchone()
        if Decimal(existing["target"]) != quote.target:
            raise ValueError("同轮 Gate TWAP 目标价冲突")
        amounts = tuple(map(stored, (quote.twap, quote.cost, quote.up_payout, quote.down_payout)))
        inserted = db.execute("INSERT OR IGNORE INTO quotes "
                              "(start,at,twap,cost,up_payout,down_payout,source,up_available,down_available) "
                              "VALUES (?,?,?,?,?,?,?,?,?)", (quote.start, quote.at, *amounts, quote.source,
                                                             quote.up_available, quote.down_available)).rowcount
        if not inserted:
            existing = db.execute("SELECT twap,cost,up_payout,down_payout FROM quotes WHERE start=? AND at=?",
                                  (quote.start, quote.at)).fetchone()
            if tuple(existing) != amounts:
                raise ValueError("同轮同一秒已有不同报价")
        return inserted

    @staticmethod
    def _settle(db, result):
        row = db.execute("SELECT target, settlement, official_outcome, official_settlement FROM rounds WHERE start=?",
                         (result.start,)).fetchone()
        if row is None:
            raise ValueError("请先补录该轮的 Gate TWAP 报价")
        if result.target is not None and result.target != Decimal(row["target"]):
            raise ValueError("历史轮次目标价与已保存的 Gate TWAP 报价不符")
        if row["official_outcome"] and row["official_outcome"] != winner(Decimal(row["target"]), result.price):
            raise ValueError("补录结算价格与 Gate 官方胜负不符")
        if row["official_settlement"] is not None:
            if Decimal(row["official_settlement"]) != result.price:
                raise ValueError("补录价格与 Gate 官方结算价不符")
            return 0
        if row["settlement"] is not None:
            if Decimal(row["settlement"]) != result.price:
                raise ValueError("该轮已有不同的 Gate 结算价")
            return 0
        db.execute("UPDATE rounds SET settlement=?,settled_at=coalesce(settled_at, ?) WHERE start=?",
                   (stored(result.price), result.settled_at, result.start))
        return 1

    @staticmethod
    def record_official_outcome(db, start, target, outcome, at, price=None):
        row = db.execute("SELECT target, official_outcome, official_settlement FROM rounds WHERE start=?",
                         (start,)).fetchone()
        if not row or Decimal(row["target"]) != target:
            return
        if row["official_outcome"] not in (None, outcome):
            raise ValueError("Gate 官方结算方向冲突")
        if price is not None and row["official_settlement"] is not None and Decimal(row["official_settlement"]) != price:
            raise ValueError("Gate 官方结算价冲突")
        if row["official_outcome"] is None or (price is not None and row["official_settlement"] is None):
            db.execute("""UPDATE rounds SET settled_at=coalesce(CASE WHEN official_outcome IS NOT NULL THEN settled_at END, ?),
                       official_outcome=?, official_settlement=coalesce(official_settlement, ?) WHERE start=?""",
                       (at, outcome, stored(price) if price is not None else None, start))

    def record_preview(self, db, quote):
        row = db.execute("SELECT target FROM rounds WHERE start=?", (quote.start,)).fetchone()
        duplicate = db.execute("SELECT 1 FROM quotes WHERE start=? AND at=?", (quote.start, quote.at)).fetchone()
        if not duplicate and (row is None or Decimal(row["target"]) == quote.target):
            self._quote(db, quote)

    def record_quote(self, values, source="manual", now=None):
        quote = Quote.parse(values, source, time.time() if now is None else now)
        with closing(self.connect()) as db, db:
            inserted = self._quote(db, quote)
        return {"added": bool(inserted), "quote": quote.display()}

    def record_settlement(self, values, now=None):
        result = Settlement.parse(values, time.time() if now is None else now)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            added = self._settle(db, result)
            target = Decimal(db.execute("SELECT target FROM rounds WHERE start=?", (result.start,)).fetchone()[0])
        return {"added": bool(added), "winner": winner(target, result.price)}

    def import_csv(self, text, now=None):
        now = time.time() if now is None else now
        lines = csv.DictReader(io.StringIO(text.removeprefix("\ufeff"), newline=""))
        if lines.fieldnames != list(COLUMNS):
            raise ValueError("CSV 表头须使用 Gate 样本模板")
        quotes = settlements = 0
        with closing(self.connect()) as db, db:
            for row in lines:
                try:
                    quotes += self._quote(db, Quote.parse(row, "csv", now))
                    if row["settlement_price"] or row["settled_at"]:
                        settlements += self._settle(db, Settlement.parse(row, now, imported=True))
                except ValueError as exc:
                    raise ValueError(f"CSV 第 {lines.line_num} 行，{exc}") from exc
        return {"quotes": quotes, "settlements": settlements}

    def research(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            rows = db.execute(RESEARCH_ROWS).fetchall()
            report = validate_gate(rows, congestion_at=congestion_reader(db))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if rows != db.execute(RESEARCH_ROWS).fetchall():
                raise ValueError("Gate 样本在验证期间发生变化，请重新验证")
            db.execute("INSERT OR REPLACE INTO report VALUES (1,?)", (json.dumps(report, allow_nan=False),))
        return report

    def state(self, now=None):
        now = time.time() if now is None else now
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            count, settled = db.execute("""SELECT count(DISTINCT quotes.start),
                count(DISTINCT CASE WHEN coalesce(official_outcome, settlement) IS NOT NULL THEN quotes.start END)
                FROM quotes JOIN rounds USING(start) WHERE quotes.at-quotes.start<?""",
                                        (PERIOD - TWAP_WINDOW,)).fetchone()
            coverage = {stage.key: db.execute(COVERAGE, (stage.first, stage.last)).fetchone()[0]
                        for stage in MODEL_STAGES}
            row = db.execute(QUOTE_ROWS + " WHERE quotes.at-quotes.start<? "
                             "ORDER BY quotes.start DESC, quotes.at DESC LIMIT 1", (PERIOD - TWAP_WINDOW,)).fetchone()
            saved = db.execute("SELECT payload FROM report WHERE id=1").fetchone()
            quote = Quote.from_row(row) if row else None
            stage_first, prior, congestion = None, None, None
            if quote:
                stage_first = db.execute("SELECT min(at) FROM quotes WHERE start=? AND at>=? AND at<=?",
                                         (quote.start, quote.start + quote.stage.first, quote.at)).fetchone()[0]
                previous = db.execute(QUOTE_ROWS + " WHERE start=? AND at>=? AND at<? ORDER BY at LIMIT 1",
                                      (quote.start, quote.at - TWAP_WINDOW, quote.at)).fetchone()
                prior = Quote.from_row(previous) if previous else None
                if quote.stage.key == "middle":
                    congestion = congestion_reader(db)(quote)
        report = json.loads(saved["payload"]) if saved else None
        if report and report.get("version") != MODEL_VERSION:
            report = None
        snapshot = quote.display() if quote else None
        if snapshot and congestion:
            snapshot["congestion"] = congestion
        if row and (row["settlement"] is not None or row["official_outcome"]):
            result = settled_winner(row, quote.target)
            price = row["official_settlement"] or row["settlement"]
            if price is not None and winner(quote.target, Decimal(price)) != result:
                price = None
            snapshot.update(settlement=price, winner=result,
                            settlement_source="gate-final" if row["official_settlement"] is not None else None)
        return {"now": now, "rounds": count, "settled": settled, "min_rounds": MIN_ROUNDS,
                "quote": snapshot, "report": report,
                "stages": [{"key": stage.key, "label": stage.label, "paired": coverage.get(stage.key, 0),
                            "remaining": [PERIOD - stage.last, PERIOD - stage.first]} for stage in MODEL_STAGES],
                "signal": gate_decision(report, quote, now, stage_first=stage_first, prior=prior,
                                        congestion=congestion)}


@dataclass(frozen=True)
class Sample:
    quote: Quote
    features: tuple[float, ...]
    actual: str | None
    settled_at: int | None
    congestion: str | None = None


def stage_samples(rows, *, congestion_at=None, middle_interval=None):
    samples = {stage.key: [] for stage in MODEL_STAGES}
    for _, group in groupby(rows, key=lambda row: row["start"]):
        seen = set()
        recent = deque()
        for row in group:
            quote = Quote.from_row(row)
            while recent and quote.at - recent[0].at > TWAP_WINDOW:
                recent.popleft()
            stage = quote.stage
            key = stage.key
            slot = (quote.at - quote.start - stage.first) // middle_interval if key == "middle" and middle_interval else 0
            checkpoint = (key, slot)
            if key in samples and checkpoint not in seen:
                actual = None
                if row["official_outcome"] is not None or row["settlement"] is not None:
                    actual = settled_winner(row, quote.target)
                prior = recent[0] if recent else None
                congestion = congestion_at(quote) if key == "middle" and congestion_at is not None else None
                samples[key].append(Sample(quote, quote.features(prior), actual, row["settled_at"], congestion))
                seen.add(checkpoint)
            recent.append(quote)
    return samples


def entry_rejection(quote, side, confidence, cutoff, price_cap):
    if not quote.available(side):
        return "depth"
    if confidence <= 0.5 or confidence < cutoff:
        return "confidence"
    breakeven = quote.breakeven(side)
    if breakeven > price_cap:
        return "price"
    if confidence <= breakeven + MIN_EDGE:
        return "edge"
    return None


def quoted_returns(scores, side, cutoff, price_cap):
    for quote, up, actual in scores:
        confidence = up if side == "up" else 1 - up
        if entry_rejection(quote, side, confidence, cutoff, price_cap):
            continue
        won = actual == side
        yield quote.at, won, (quote.payout(side) if won else Decimal(0)) - quote.cost


def evaluate(scores, side, cutoff, price_cap):
    samples = hits = 0
    pnl = Decimal(0)
    for _, won, change in quoted_returns(scores, side, cutoff, price_cap):
        samples += 1
        hits += won
        pnl += change
    return entry_stats(samples, hits, pnl, price_cap)


def entry_stats(samples, hits, pnl, price_cap):
    result = accuracy(samples, hits)
    return {**asdict(result), "net_usdt": float(pnl),
            "qualified": result.qualified and result.lower >= price_cap + MIN_EDGE and pnl > 0}


def select_entry_rule(scores, side):
    eligible = []
    for quote, up, actual in scores:
        confidence = up if side == "up" else 1 - up
        if not quote.available(side) or confidence <= .5:
            continue
        payout = quote.payout(side)
        breakeven = float(quote.cost / payout)
        if confidence > breakeven + MIN_EDGE and breakeven <= PRICE_CAPS[-1]:
            won = actual == side
            eligible.append((confidence, breakeven, won, (payout if won else Decimal(0)) - quote.cost))

    choices = []
    for cutoff in CUTOFFS:
        for cap in PRICE_CAPS:
            samples = hits = 0
            pnl = Decimal(0)
            for confidence, breakeven, won, change in eligible:
                if confidence >= cutoff and breakeven <= cap:
                    samples += 1
                    hits += won
                    pnl += change
            choices.append((cutoff, cap, entry_stats(samples, hits, pnl, cap)))
    return max(choices, key=lambda item: (
        item[2]["qualified"], item[2]["samples"] >= MIN_SAMPLES,
        item[2]["samples"] if item[2]["qualified"] else item[2]["lower"] or 0,
        item[2]["samples"],
    ))


def filter_entry_scores(samples, scores):
    return [score for sample, score in zip(samples, scores) if not skip_congested(sample.congestion, score[1])]


@dataclass(frozen=True)
class EntryCalibration:
    kind: str
    weights: list[float]
    scores: list
    rules: dict


def stage_examples(samples):
    return [Example(s.quote.at, s.features, float(s.actual == "up")) for s in samples]


def stage_scores(kind, weights, samples):
    return [(s.quote, model_probability(kind, weights, s.features), s.actual) for s in samples]


def calibrate_entry_model(training, calibration):
    """Choose the model and rules using confirmed calibration rounds only."""
    ranked = []
    for kind, weights in model_candidates(stage_examples(training)):
        scores = stage_scores(kind, weights, calibration)
        entries = filter_entry_scores(calibration, scores)
        rules = {side: select_entry_rule(entries, side) for side in DIRECTIONS}
        stats = [rule[2] for rule in rules.values()]
        qualified = sum(item["qualified"] for item in stats)
        profitable = sum(item["samples"] >= MIN_SAMPLES and item["net_usdt"] > 0 for item in stats)
        has_trades = any(item["samples"] for item in stats)
        brier = sum((up - (actual == "up")) ** 2 for _, up, actual in scores)
        # A small fill count only establishes that the candidate can be replayed.
        ranked.append(((qualified, profitable, has_trades, -brier),
                       EntryCalibration(kind, weights, entries, rules)))
    selected = max(ranked, key=lambda candidate: candidate[0])[1]
    original = next(candidate for _, candidate in ranked if candidate.kind == "original")
    return selected, original


def validate_stage(samples):
    if len(samples) < MIN_ROUNDS:
        return {"ready": False, "rounds": len(samples), "reason": f"该阶段至少需要 {MIN_ROUNDS} 轮配对"}
    half, three_quarters = len(samples) // 2, len(samples) * 3 // 4
    training = [s for s in samples[:half] if s.settled_at < samples[half].quote.at]
    calibration = [s for s in samples[half:three_quarters] if s.settled_at < samples[three_quarters].quote.at]
    held_out = samples[three_quarters:]
    if min(len(training), len(calibration)) < MIN_SAMPLES or len({s.actual for s in training}) < 2:
        return {"ready": False, "rounds": len(samples), "reason": "按结算确认时间切分后，可用样本或训练结果类别不足"}
    if samples[0].quote.stage.key == "middle":
        selected, baseline = calibrate_entry_model(training, calibration)
        kind, weights, rules = selected.kind, selected.weights, selected.rules
        original = baseline.weights
    else:
        kind = "original"
        weights = original = fit(stage_examples(training))
        calibrated_entries = filter_entry_scores(calibration, stage_scores(kind, weights, calibration))
        rules = {side: select_entry_rule(calibrated_entries, side) for side in DIRECTIONS}

    test = stage_scores(kind, weights, held_out)
    test_entries = filter_entry_scores(held_out, test)
    directions = {}
    for side, (cutoff, cap, selected) in rules.items():
        evaluated = evaluate(test_entries, side, cutoff, cap)
        directions[side] = {**evaluated, "cutoff": cutoff, "price_cap": cap, "calibration": selected,
                            "qualified": selected["qualified"] and evaluated["qualified"]}
    model_brier = market_brier = 0.0
    hits = original_hits = 0
    rejected = dict.fromkeys(("congestion", "depth", "confidence", "price", "edge"), 0)
    for sample, (quote, up, actual) in zip(held_out, test):
        outcome = float(actual == "up")
        hits += up != .5 and (up > .5) == bool(outcome)
        baseline = model_probability("original", original, sample.features)
        original_hits += baseline != .5 and (baseline > .5) == bool(outcome)
        model_brier += (up - outcome) ** 2
        market_brier += (quote.market_up - outcome) ** 2
        side = "up" if up >= 0.5 else "down"
        rule = directions[side]
        reason = "congestion" if skip_congested(sample.congestion, up) else entry_rejection(
            quote, side, max(up, 1 - up), rule["cutoff"], rule["price_cap"])
        if reason:
            rejected[reason] += 1
    return {"ready": True, "rounds": len(samples), "training_rounds": len(training),
            "calibration_rounds": len(calibration), "validation_rounds": len(test),
            "model_kind": kind, "hits": hits, "original_hits": original_hits,
            "weights": weights, "directions": directions, "rejected": rejected,
            "model_brier": model_brier / len(test), "market_brier": market_brier / len(test),
            "validation_start": held_out[0].quote.at, "validation_end": max(s.settled_at for s in held_out)}


def validate_gate(rows, *, congestion_at=None):
    samples = stage_samples(rows, congestion_at=congestion_at)
    rounds = len({sample.quote.start for stage in samples.values() for sample in stage})
    if rounds < MIN_ROUNDS:
        raise ValueError(f"已有 {rounds} / {MIN_ROUNDS} 轮报价和 Gate 结算配对的样本")
    stages = {key: validate_stage(data) for key, data in samples.items()}
    return {"version": MODEL_VERSION, "rounds": rounds, "target": TARGET, "min_edge": MIN_EDGE,
            "min_direction_samples": MIN_SAMPLES, "stages": stages}


def gate_decision(report, quote, now, *, stage_first=None, prior=None, congestion=None):
    def observe(reason, prediction=None):
        return {"status": "observe", "reason": reason, **(prediction or {})}

    if quote is None:
        return observe("等待真实 Gate TWAP 报价")
    if quote.start + PERIOD - TWAP_WINDOW <= now < quote.start + PERIOD:
        return observe("盘中采样已结束，等待下一轮 Gate 报价")
    if report is None or report.get("version") != MODEL_VERSION or report["target"] != TARGET:
        return observe("等待 Gate 结算配对和分阶段独立验证")
    stage = report["stages"].get(quote.stage.key)
    if stage is None:
        return observe("等待下一轮 Gate 报价")
    if not stage["ready"]:
        return observe(stage["reason"])
    if now >= quote.start + PERIOD:
        return observe("该 Gate 合约已经到期")
    stage_end = quote.start + quote.stage.last + 1
    if now >= stage_end:
        return observe("等待新阶段的 Gate 报价")
    if quote.at <= stage["validation_end"] or not 0 <= now - quote.at <= FRESH_SECONDS:
        return observe("等待新轮次的最新 Gate 报价")
    if stage_first is not None and quote.at != stage_first:
        return observe("该轮此阶段已取过首条报价，等待下一阶段")
    up = model_probability(stage.get("model_kind", "original"), stage["weights"], quote.features(prior))
    side = "up" if up >= 0.5 else "down"
    confidence = up if side == "up" else 1 - up
    prediction = {"up_probability": up, "down_probability": 1 - up}
    if quote.stage.key == "middle" and skip_congested(congestion, up):
        return observe("盘中贴近目标价、短时波幅小，模型方向置信度低", prediction)
    if not stage["directions"][side]["qualified"]:
        return observe("该阶段、该方向的独立验证未达到放行门槛", prediction)
    if not quote.available(side):
        return observe("按当前盘口，5 USDT 未达到该方向的数量或深度条件", prediction)
    rules = stage["directions"][side]
    if entry_rejection(quote, side, confidence, rules["cutoff"], rules["price_cap"]):
        return observe("模型概率或本轮报价未达到放行条件", prediction)
    return {"status": "signal", "reason": "Gate TWAP 入场信号", "side": side, **prediction,
            "expires": min(quote.at + FRESH_SECONDS, stage_end)}
