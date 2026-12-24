"""Paired Gate forecasts for research. No orders or wallet transfers."""

import json
import math
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby, islice
from pathlib import Path
from threading import Event

from .storage import DEFAULT_GATE_DB
from . import gate_price_calibration as calibration, gate_price_model, spot_flow, flow_models, gate_entry
from .gate_congestion import congestion_reader, skip_congested
from .gate_paper import BASE_EDGE, BASE_STAKE, MIDDLE, check_opening_book, paper_order
from .gate_regime import entry_trend
from .gate_samples import FEED_ERRORS, fetch_data, market_preview, unpack_event
from .gate_stake import reprice_preview
from .gate_twap import PERIOD, Quote, decimal, stored
from .gate_walk_forward import WINDOW, display_stats, profit_stats
from .signals import MIN_SAMPLES, Example, fit, probability

VERSION = "book-path-v1"
HISTORY = 200
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_shadow (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL,
    at INTEGER NOT NULL, trained_through INTEGER NOT NULL,
    market REAL NOT NULL, baseline REAL NOT NULL, candidate REAL NOT NULL,
    baseline_side TEXT, candidate_side TEXT,
    PRIMARY KEY(version,start,at)
);
CREATE TABLE IF NOT EXISTS gate_price_forecasts (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL,
    at INTEGER NOT NULL, trained_through INTEGER NOT NULL CHECK(trained_through < at),
    up REAL NOT NULL CHECK(up BETWEEN 0 AND 1), eligible_side TEXT,
    PRIMARY KEY(version,start,at)
);
CREATE TABLE IF NOT EXISTS gate_price_adjusted (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL,
    at INTEGER NOT NULL, calibrated_through INTEGER NOT NULL CHECK(calibrated_through < at),
    rounds INTEGER NOT NULL, candidates INTEGER NOT NULL,
    temperature_inverse REAL NOT NULL, edge_weight REAL NOT NULL,
    direction_up REAL NOT NULL, confidence REAL NOT NULL, entry_side TEXT,
    PRIMARY KEY(version,start,at)
);
CREATE TABLE IF NOT EXISTS gate_shadow_probe (
    version TEXT NOT NULL, start INTEGER NOT NULL, trigger_at INTEGER NOT NULL,
    at INTEGER NOT NULL, payload TEXT NOT NULL, baseline REAL NOT NULL,
    candidate REAL NOT NULL, candidate_side TEXT,
    PRIMARY KEY(version,start)
);
"""
BOOKS = """
SELECT g.start,g.event_id,g.target,p.at,p.payload,q.twap,g.settled_at,g.official_outcome
FROM gate_public_rounds g JOIN gate_public_previews p USING(event_id)
LEFT JOIN quotes q ON q.start=g.start AND q.at=p.at AND q.source='gate-preview'
WHERE g.final_price_verified=1 AND g.official_outcome IN ('Up','Down')
  AND g.settled_at>=g.start+300 AND g.settled_at<? AND p.at-g.start BETWEEN 60 AND 239
ORDER BY g.start DESC,p.at
"""


def unpack(row):
    data = json.loads(row["payload"])
    twap = data.get("observed_twap", row["twap"])
    if twap is None:
        return None
    up, down = (data["sides"][s] for s in ("up", "down"))
    return Quote(
        row["start"],
        row["at"],
        Decimal(row["target"]),
        Decimal(twap),
        BASE_STAKE,
        Decimal(up["payout"]),
        Decimal(down["payout"]),
        "gate-preview",
    )


def valid_book(at, payload):
    if check_opening_book(payload) or not reprice_preview(payload, BASE_STAKE):
        return False
    sides = json.loads(payload)["sides"]
    stamps = [sides[side].get("book_at_ms") for side in ("up", "down")]
    return (
        all(type(t) is int and (at - 10) * 1000 <= t < (at + 1) * 1000 for t in stamps)
        and abs(stamps[0] - stamps[1]) <= 3000
    )


def features(db, event_id, quote, payload):
    if not valid_book(quote.at, payload):
        return None
    sides = json.loads(payload)["sides"]

    # Down asks and up asks are complementary contracts, not BTC spot depth.
    def depth(side):
        return sum(float(size) / (i + 1) for i, (_, size) in enumerate(sides[side]["asks"]))

    up, down = depth("up"), depth("down")
    imbalance = (down - up) / (down + up)
    path = db.execute(
        """SELECT at,twap FROM gate_public_quotes WHERE event_id=? AND at>=? AND at<?
                         ORDER BY at""",
        (event_id, quote.at - 60, quote.at),
    ).fetchall()
    path = [*path, (quote.at, quote.twap)]
    covered = quote.at - path[0][0] >= 45 and all(b[0] - a[0] <= 20 for a, b in zip(path, path[1:]))
    moves = [float(b[1]) - float(a[1]) for a, b in zip(path, path[1:])] if covered else []
    travel = sum(map(abs, moves))
    momentum = sum(moves) / travel if travel else 0.0
    gap = (float(quote.twap) - float(quote.target)) / max(travel, float(quote.target) * 0.0005)
    gap = math.tanh(gap) if covered else 0.0
    market = quote.market_up
    return (imbalance, momentum, gap * abs(momentum), gap * (1 - abs(momentum)), 2 * market - 1)


def logit(p):
    return math.log(p / (1 - p))


@dataclass(frozen=True)
class Forecast:
    through: int
    weights: tuple

    def predict(self, market, values):
        adjusted = probability(self.weights, values, offset=logit(market))
        return (market + adjusted) / 2


def train(examples, before):
    # One first usable forecast per round. Never train on unresolved outcomes.
    rows = [r for r in examples if r[0] < before][-HISTORY:]
    if len(rows) < HISTORY or len({r[3] for r in rows}) < 2:
        return None
    training = [Example(t, x, y) for t, p, x, y in rows]
    weights = fit(training, offsets=[logit(p) for t, p, x, y in rows])
    return Forecast(max(r[0] for r in rows), tuple(weights))


def first_examples(db, before):
    for _, group in groupby(db.execute(BOOKS, (before,)), key=lambda r: r["start"]):
        for row in group:
            quote = unpack(row)
            if quote:
                x = features(db, row["event_id"], quote, row["payload"])
                if x is not None:
                    yield row["settled_at"], quote.market_up, x, int(row["official_outcome"] == "Up")
                    break


def eligible(up, payload, congestion, trend):
    if up == 0.5 or skip_congested(congestion, up):
        return None
    side = "up" if up > 0.5 else "down"
    if trend and side != trend:
        return None
    order, _ = paper_order(payload, side, max(up, 1 - up), BASE_STAKE, congestion)
    return side if order else None


def calibrated_entry(cal, up, market, side, payload, congestion, trend):
    confidence = cal.entry_confidence(up, market)
    if side is None or confidence <= .5:
        return confidence, None
    adjusted = confidence if side == "up" else 1 - confidence
    return confidence, side if eligible(adjusted, payload, congestion, trend) == side else None


class Shadow:
    def __init__(self, history):
        self.model = None
        self.tape_model = (None, None)
        self.price_model = None
        self.calibration = None
        self.spot = spot_flow.SpotFeed()
        self.stage_calibration = None
        self.flow_bundle = (None, None)
        self.history = history
        self._requested = Event()
        self._trigger = None
        with closing(history.connect()) as db:
            db.executescript(SCHEMA + spot_flow.SCHEMA + flow_models.SCHEMA + gate_entry.SCHEMA)

    def refresh(self, db, before):
        rows = list(islice(first_examples(db, before), HISTORY))
        self.model = train(rows[::-1], before)
        try:
            self.price_model = gate_price_model.train_price_model(db, before)
        except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
            self.price_model = None
            print(f"Gate 独立价格模型暂停（{exc}）", flush=True)

        try:
            seed = self.history.path.with_suffix(".price-seed.json")
            history = calibration.training_history(db, seed, VERSION, before)
            self.calibration = calibration.fit_calibration(history, before)
        except (*FEED_ERRORS, OSError, ArithmeticError, IndexError) as exc:
            self.calibration = None
            print(f"Gate 概率校准暂停（{exc}）", flush=True)

        # Publish a single snapshot so the quote thread never mixes two training cycles.
        self.tape_model = (self.price_model, self.calibration)
        try:
            seed = self.history.path.with_suffix(".stage-seed.json")
            stages = gate_entry.training_history(db, seed, VERSION, before)
            self.stage_calibration = gate_entry.fit(stages, before)
        except (*FEED_ERRORS, OSError, ArithmeticError, IndexError) as exc:
            self.stage_calibration = None
            print(f"Gate 分时校准暂停（{exc}）", flush=True)

        # Publish a complete pair in one assignment. The preview thread may
        # still need the previous fitted generation while a settlement retrains.
        linear, alternatives = None, None
        try:
            training = spot_flow.training_rows(db, before, gate_price_model.VERSION)
            linear = spot_flow.fit_rows(training)
            if linear is not None:
                alternatives = flow_models.train(db, training)
        except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
            print(f"Gate 现货模型训练异常（{exc}）", flush=True)
        self.flow_bundle = linear, alternatives

    def score(self, db, event_id, q, payload, baseline):
        model = self.model
        if model is None or model.through >= q.at or q.stage != MIDDLE:
            return
        x = features(db, event_id, q, payload)
        if x is None:
            return
        candidate = model.predict(q.market_up, x)
        congestion = congestion_reader(db)(q)
        trend = entry_trend(db, q, event_id)
        sides = [eligible(p, payload, congestion, trend) for p in (baseline, candidate)]
        return model.through, candidate, *sides

    def record_price(self, db, event_id, q, payload):
        model = self.price_model
        if model is None:
            return
        up = gate_price_model.predict_quote(db, model, event_id, q)
        if up is None:
            return
        congestion, trend = congestion_reader(db)(q), entry_trend(db, q, event_id)
        side = eligible(up, payload, congestion, trend)
        saved = db.execute("INSERT OR IGNORE INTO gate_price_forecasts VALUES (?,?,?,?,?,?,?)",
                           (gate_price_model.VERSION, event_id, q.start, q.at, model.through, up, side))
        if not saved.rowcount:
            return
        try:
            flow = self.spot.record(db, event_id, q)
            model, alternatives = self.flow_bundle
            if flow is not None and model is not None:
                pred = model.predict(flow, up)
                if pred is not None:
                    db.execute("INSERT OR IGNORE INTO gate_flow_forecasts VALUES (?,?,?,?,?,?,?)",
                               (spot_flow.VERSION, event_id, q.start, q.at, model.through,
                                pred, eligible(pred, payload, congestion, trend)))
                    if alternatives and (pair := alternatives.predict(flow, up, q)):
                        markov, tree = pair
                        db.execute("INSERT OR IGNORE INTO gate_flow_challengers VALUES (?,?,?,?,?,?,?,?,?)",
                                   (flow_models.VERSION, event_id, q.start, q.at, alternatives.through,
                                    markov, eligible(markov, payload, congestion, trend),
                                    tree, eligible(tree, payload, congestion, trend)))
        except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
            print(f"Gate 现货对照跳过（{exc}）", flush=True)
        cal = self.calibration
        if cal is None or cal.through >= q.at:
            return
        confidence, adjusted_side = calibrated_entry(cal, up, q.market_up, side, payload, congestion, trend)
        db.execute("INSERT OR IGNORE INTO gate_price_adjusted VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (calibration.VERSION, event_id, q.start, q.at, cal.through, cal.rounds,
                    cal.candidates, cal.temperature_inverse, cal.edge_weight, cal.direction(up),
                    confidence, adjusted_side))

        try:
            fitted = self.stage_calibration
            stage = fitted.at(q.start, q.at) if fitted else None
            if stage is not None:
                confidence, arm = gate_entry.candidate(stage, up, q.market_up, side,
                    lambda p, direction: eligible(p, payload, congestion, trend) == direction)
                db.execute("INSERT OR IGNORE INTO gate_stage_forecasts VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (gate_entry.VERSION, event_id, q.start, q.at, fitted.through, stage.samples,
                            stage.market_slope, stage.residual_slope, confidence, arm))
        except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
            print(f"Gate 分时校准记录跳过（{exc}）", flush=True)

    def record(self, db, event_id, q, payload, baseline):
        scored = self.score(db, event_id, q, payload, baseline)
        if scored is None:
            return
        through, candidate, base_side, side = scored
        saved = db.execute(
            "INSERT OR IGNORE INTO gate_shadow VALUES (?,?,?,?,?,?,?,?,?,?)",
            (VERSION, event_id, q.start, q.at, through, q.market_up, baseline, candidate, base_side, side),
        ).rowcount
        if saved:
            try:
                self.record_price(db, event_id, q, payload)
            except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
                print(f"Gate 独立价格预测跳过（{exc}）", flush=True)
        if not saved or not side or (candidate - .5) * (baseline - .5) <= 0 or q.at - q.start >= MIDDLE.last:
            return
        if not db.execute("""SELECT 1 FROM gate_shadow WHERE version=? AND start=?
                          AND at<? AND candidate_side IS NOT NULL LIMIT 1""", (VERSION, q.start, q.at)).fetchone():
            self._trigger = (event_id, q)
            self._requested.set()

    @staticmethod
    def paper_confirmation(db, event_id, quote, enabled_at):
        first = db.execute("""SELECT * FROM gate_shadow WHERE version=? AND start=?
            AND event_id=? AND at BETWEEN ? AND ? AND candidate_side IS NOT NULL ORDER BY at LIMIT 1""",
            (VERSION, quote.start, event_id, enabled_at, quote.at)).fetchone()
        if first is None:
            return None, "双模型等待达到含费入场条件的盘口"
        side = first["candidate_side"]
        if not probability_agrees(first["baseline"], side):
            return None, "双模型首个候选盘口方向不一致，本轮跳过"
        if first["at"] == quote.at:
            return None, "双模型首次同向，等待 10 秒内的下一份盘口"
        books = list(db.execute("""SELECT at,payload FROM gate_public_previews
            WHERE event_id=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 2""",
            (event_id, first["at"], quote.at)))
        if len(books) < 2 or books[1]["at"] - first["at"] > 10:
            return None, "双模型复核超时，本轮跳过"
        if books[1]["at"] != quote.at:
            return None, "双模型未在下一份盘口完成确认，本轮跳过"
        second = db.execute("""SELECT * FROM gate_shadow WHERE version=? AND start=?
            AND event_id=? AND at=?""", (VERSION, quote.start, event_id, quote.at)).fetchone()
        if second is None or confirmation([first, second], books) is None:
            return None, "双模型复核未通过方向或含费优势要求，本轮跳过"
        confidence = second["candidate"] if side == "up" else 1 - second["candidate"]
        payout = reprice_preview(books[1]["payload"], BASE_STAKE)[side][0]
        return (side, confidence, payout), None

    @staticmethod
    def stage_confirmation(db, event_id, quote, enabled_at):
        begin = max(enabled_at,quote.start+MIDDLE.first)
        books = list(db.execute("""SELECT at,payload FROM gate_public_previews
                WHERE event_id=? AND at BETWEEN ? AND ? ORDER BY at""",(event_id,begin,quote.at)))
        rows = list(db.execute("""SELECT f.*,p.up,p.eligible_side,s.market FROM gate_stage_forecasts f
            JOIN gate_price_forecasts p USING(start,event_id,at) JOIN gate_shadow s USING(start,event_id,at)
            WHERE f.version=? AND p.version=? AND s.version=? AND f.event_id=? AND f.start=?
              AND f.through<f.at AND p.trained_through<f.at AND s.trained_through<f.at
              AND f.samples>=? AND f.at BETWEEN ? AND ? ORDER BY f.at""",
            (gate_entry.VERSION,gate_price_model.VERSION,VERSION,event_id,quote.start,
             gate_entry.MIN_STAGE,begin,quote.at)))
        if not rows or rows[-1]["at"] != quote.at:
            return None,"等待完整的分时校准与新盘口"
        for row in rows:
            side = row["entry_side"]
            if side and (side != row["eligible_side"] or not gate_entry.aligned(row["up"],row["market"],side)
                         or not .5 < row["confidence"] <= max(row["up"],1-row["up"])):
                return None,"校准数据与原始报价不匹配"
        matched,status = gate_entry.confirm(rows,books,execution)
        if not matched:
            return None,status
        if matched["at"] != quote.at:
            return None,"本轮确认时点已过"
        side = matched["entry_side"]
        fill = execution(books[-1],books,side,matched["confidence"],0)
        if not fill or fill[0] != quote.at:
            return None,"盘口深度或含费优势不足"
        return (side,max(matched["up"],1-matched["up"]),matched["confidence"],stored(fill[1])),None

    @staticmethod
    def calibrated_confirmation(db, event_id, quote, enabled_at):
        # The archived policy is binding. Neither the legacy candidate nor a probe
        # can replace a missing calibration or skip an intervening preview.
        records = list(db.execute(
            """SELECT c.at,c.entry_side AS candidate_side,c.confidence,c.direction_up,
                      c.edge_weight,p.up,p.eligible_side,
                      CASE WHEN p.up>.5 THEN c.confidence ELSE 1-c.confidence END AS candidate
               FROM gate_price_adjusted c JOIN gate_price_forecasts p USING(start,event_id,at)
               WHERE c.version=? AND p.version=? AND c.event_id=? AND c.start=?
                 AND c.calibrated_through<c.at AND p.trained_through<c.at
                 AND c.at BETWEEN ? AND ? ORDER BY c.at""",
            (calibration.VERSION, gate_price_model.VERSION, event_id, quote.start,
             max(enabled_at, quote.start + MIDDLE.first), quote.at)))
        first = next((r for r in records if r["candidate_side"]), None)
        current = records[-1] if records and records[-1]["at"] == quote.at else None
        if not first:
            if current is None:
                return None, "等待有效盘口和连续 TWAP 采样"
            if current["edge_weight"] == 0:
                return None, "近期样本未显示独立优势，等待后续结算更新"
            if current["eligible_side"] is None:
                return None, "方向、趋势或含费报价未满足入场条件"
            return None, f"校准后胜率 {current['confidence']:.1%}，未通过含费优势或粘连检查"
        if first["at"] == quote.at:
            return None, "首份报价通过，等待 10 秒内下一份盘口"
        books = list(db.execute("""SELECT at,payload FROM gate_public_previews
            WHERE event_id=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 2""",
            (event_id, first["at"], quote.at)))
        if len(books) != 2 or books[1]["at"] != quote.at or quote.at - first["at"] > 10:
            return None, "未在紧接的盘口完成确认，本轮跳过"
        if current is None or confirmation(records, books, require_baseline=False) is None:
            return None, "下一份盘口未通过方向、时效或含费复核，本轮跳过"
        side = current["candidate_side"]
        for row in (first, current):
            if (row["eligible_side"] != side or row["confidence"] <= .5
                    or not probability_agrees(row["direction_up"], side)
                    or not probability_agrees(row["up"], side)):
                return None, "校准数据不一致，本轮跳过"
        fill = execution(books[1], books, side, current["confidence"], 0)
        if not fill:
            return None, "确认报价深度或含费优势不足"
        raw = current["up"] if side == "up" else 1-current["up"]
        return (side, raw, current["confidence"], stored(fill[1])), None

    def run_probe(self, stop, forecast):
        """One extra public snapshot per first agreement. Never enter the wallet collector."""
        while not stop.is_set():
            if not self._requested.wait(1):
                continue
            self._requested.clear()
            event_id, trigger = self._trigger
            if stop.wait(max(0, trigger.at + 2 - time.time())):
                return
            try:
                self.probe(event_id, trigger, forecast)
            except (*FEED_ERRORS, ArithmeticError, IndexError) as exc:
                print(f"Gate 加速复核跳过（{exc}）", flush=True)
                if "HTTP 429" in str(exc):
                    stop.wait(120)

    def probe(self, event_id, trigger, forecast):
        deadline = min(trigger.at + 10, trigger.start + MIDDLE.last)
        if int(time.time()) > deadline:
            return
        with closing(self.history.connect()) as db, db:
            first = db.execute("""SELECT candidate_side FROM gate_shadow WHERE version=? AND event_id=?
                                AND start=? AND at=?""", (VERSION, event_id, trigger.start, trigger.at)).fetchone()
            if not first or not first[0] or has_next_book(db, event_id, trigger.at):
                return
            event = fetch_data("/event-contract/events/" + event_id)
            eid, start, _, market = unpack_event(event)
            if (eid != event_id or start != trigger.start or event["closed"] is not False
                    or market["closed"] is not False or market["accepting_orders"] is not True
                    or decimal(market["price_to_beat"], "目标价") != trigger.target or int(time.time()) > deadline):
                return
            snapshot = market_preview(event, market)
            at = int(time.time())
            if not snapshot or not trigger.at < at <= deadline or has_next_book(db, eid, trigger.at):
                return
            twap = decimal(market["crypto_current_price"], "Gate TWAP")
            payload = json.dumps({**snapshot, "observed_twap": str(twap)}, allow_nan=False)
            quote = unpack(dict(at=at, start=start, target=trigger.target, twap=None, payload=payload))
            prediction = forecast(db, quote)
            if prediction is None:
                return
            scored = self.score(db, eid, quote, payload, prediction[1])
            if scored is not None:
                db.execute("INSERT OR IGNORE INTO gate_shadow_probe VALUES (?,?,?,?,?,?,?,?)",
                           (VERSION, start, trigger.at, at, payload, prediction[1], scored[1], scored[3]))


def has_next_book(db, event_id, at):
    return db.execute("SELECT 1 FROM gate_public_previews WHERE event_id=? AND at>? LIMIT 1",
                      (event_id, at)).fetchone() is not None


def execution(trigger, books, side, confidence, delay):
    at, payload = trigger
    if delay:
        # Use exactly the first observed book in the window. No shopping for a good fill.
        newer = next(((t, p) for t, p in books if t >= at + delay), None)
        if not newer or newer[0] > at + (10 if delay == 1 else 20):
            return None
        t, raw = newer
        if not valid_book(t, raw):
            return None
        old = json.loads(payload)["sides"][side]["book_at_ms"]
        stamp = json.loads(raw)["sides"][side]["book_at_ms"]
        if not max(old, at * 1000) < stamp < (t + 1) * 1000 or stamp < (t - 10) * 1000:
            return None
        at, payload = t, raw
    prices = reprice_preview(payload, BASE_STAKE)
    if not prices or not prices[side][1]:
        return None
    payout = Decimal(prices[side][0])
    if Decimal(str(confidence)) <= BASE_STAKE / payout + BASE_EDGE:
        return None
    return at, payout


def probability_agrees(up, side):
    return up > .5 if side == "up" else up < .5


def confirmation(records, books, *, require_baseline=True):
    """A missing or failed next book ends the attempt, including in price-only replay."""
    first = next((r for r in records if r["candidate_side"]), None)
    if not first:
        return None
    side = first["candidate_side"]

    if require_baseline and not probability_agrees(first["baseline"], side):
        return None
    confidence = max(first["candidate"], 1 - first["candidate"])
    payload = dict(books).get(first["at"])
    if not payload:
        return None
    fill = execution((first["at"], payload), books, side, confidence, 1)
    if not fill:
        return None
    second = next((r for r in records if r["at"] == fill[0]), None)
    if (second and second["candidate_side"] == side
            and (not require_baseline or probability_agrees(second["baseline"], side))):
        return second
    return None


def summarize(trades, origin):
    stats = profit_stats(trades, stake=BASE_STAKE)
    blocks = defaultdict(Decimal)
    for at, _, net in trades:
        blocks[(at - origin) // WINDOW] += net
    stats.pop("drawdown_rate")
    stats["mean"] = stats["net"] / len(trades) if trades else None
    stats["without_best"] = stats["net"] - max(blocks.values()) if blocks else None
    stats["active_windows"] = len(blocks)
    return display_stats(stats)


def acceptable(base, candidate):
    # Hit rate alone never authorizes a change, even at 100%.
    return (
        min(base["trades"], candidate["trades"]) >= MIN_SAMPLES
        and candidate["net"] > max(0, base["net"])
        and candidate["mean"] > max(0, base["mean"])
        and candidate["loss"] <= base["loss"]
        and candidate["drawdown"] <= base["drawdown"]
        and candidate["without_best"] > 0
    )


def early_confirmation(records, books, probe):
    """Use the first fresh confirmation only. A failed early check cannot be retried."""
    if probe is not None:
        first = next((r for r in records if r["candidate_side"]), None)
        at = probe["at"]
        if (first and first["at"] == probe["trigger_at"] and first["at"] < at <= first["at"] + 10
                and at <= first["start"] + MIDDLE.last
                and not any(first["at"] < t <= at for t, _ in books)):
            return confirmation([first, probe], [(first["at"], dict(books).get(first["at"])),
                                                 (at, probe["payload"])])
    return confirmation(records, books)


def entry_calibration(db, records, books, buckets):
    """Compare predicted and observed returns near the breakeven line."""
    saved = set()
    records_at = {row["at"]: row for row in records}
    congestion = congestion_reader(db)
    for at, payload in books:
        row = records_at.get(at)
        if row is None:
            continue
        prices = reprice_preview(payload, BASE_STAKE)
        if not prices:
            continue
        context = None
        for model in ("baseline", "candidate"):
            up = row[model]
            if up == .5:
                continue
            side = "up" if up > .5 else "down"
            payout, available = prices[side]
            if not available:
                continue
            payout = Decimal(payout)
            confidence = Decimal(str(max(up, 1 - up)))
            breakeven = BASE_STAKE / payout
            edge = confidence - breakeven
            if edge < Decimal("-0.02") or edge > Decimal("0.03"):
                continue
            band = "minus_2_to_0_pp" if edge <= 0 else "0_to_1_pp" if edge <= BASE_EDGE else "1_to_3_pp"
            phase = (at - row["start"]) // 60
            key = (model, phase, band)
            if key in saved:
                continue
            if context is None:
                quote = unpack({**dict(row), "payload": payload})
                if quote is None:
                    break
                context = congestion(quote), entry_trend(db, quote, row["event_id"])
            regime, trend = context
            if skip_congested(regime, up):
                continue
            if trend and side != trend:
                continue
            saved.add(key)
            hit = row["official_outcome"].lower() == side
            buckets[key].append((confidence, breakeven, hit, confidence * payout - BASE_STAKE,
                                 payout * hit - BASE_STAKE))


def calibration_summary(buckets):
    return [
        {
            "model": model,
            "seconds_after_open": [phase * 60, phase * 60 + 59],
            "edge_band": band,
            "rounds": len(samples),
            "estimated_win_rate": float(sum(row[0] for row in samples) / len(samples)),
            "mean_breakeven": float(sum(row[1] for row in samples) / len(samples)),
            "observed_win_rate": sum(row[2] for row in samples) / len(samples),
            "expected_net": round(float(sum(row[3] for row in samples)), 2),
            "observed_net": float(sum(row[4] for row in samples)),
        }
        for (model, phase, band), samples in sorted(buckets.items())
    ]


def evaluate(db, rows, now, *, probes=None, audit=False, independent=False):
    errors = defaultdict(list)
    trades = defaultdict(list)
    entry_rounds = defaultdict(dict)
    paired_cost = defaultdict(Decimal)
    buckets = defaultdict(list)
    origin = None
    for start, group in groupby(rows, key=lambda r: r["start"]):
        records = list(group)
        first = records[0]
        if not start + PERIOD <= first["settled_at"] <= now:
            continue
        if origin is None:
            origin = start
        actual = first["official_outcome"].lower()
        for key in ("market", "baseline", "candidate"):
            errors[key].append((first[key] - (actual == "up")) ** 2)
        books = list(
            db.execute(
                """SELECT at,payload FROM gate_public_previews WHERE event_id=?
            AND at BETWEEN ? AND ? ORDER BY at""",
                (first["event_id"], start + MIDDLE.first, start + MIDDLE.last),
            )
        )
        if audit:
            entry_calibration(db, records, books, buckets)
        decisions = {
            "baseline": next((r for r in records if r["baseline_side"]), None),
            "candidate": confirmation(records, books, require_baseline=not independent),
        }
        if probes is not None:
            decisions["accelerated"] = early_confirmation(records, books, probes.get(start))
        for key, r in decisions.items():
            if not r:
                continue
            model = "candidate" if key == "accelerated" else key
            side = r[model + "_side"]
            confidence = r[model] if side == "up" else 1 - r[model]
            payload = r["payload"] if key == "accelerated" and r is probes.get(start) else dict(books).get(r["at"])
            if not payload:
                continue
            trigger = (r["at"], payload)
            reference = execution(trigger, books, side, confidence, 0)
            if not reference:
                continue
            for delay in (0, 1, 10):
                fill = execution(trigger, books, side, confidence, delay)
                if fill:
                    t, payout = fill
                    hit = side == actual
                    paired_cost[key, delay] += reference[1] * hit - BASE_STAKE
                    trades[key, delay].append((t, hit, payout * hit - BASE_STAKE))
                    if delay == 0:
                        entry_rounds[key][start] = trades[key, delay][-1]
    result = {"rounds": len(errors["market"]), "brier": {k: sum(v) / len(v) for k, v in errors.items() if v}}
    keys = ["baseline", "candidate"]
    if probes is not None:
        keys.append("accelerated")
    for key in keys:
        result[key] = {d: summarize(trades[key, d], origin) for d in (0, 1, 10)}
        for d in (1, 10):
            change = sum((net for _, _, net in trades[key, d]), Decimal(0)) - paired_cost[key, d]
            result[key][d]["matched_change"] = float(change) if trades[key, d] else None
            result[key][d]["unfilled"] = result[key][0]["trades"] - result[key][d]["trades"]
    result["passed"] = all(
        acceptable(result["baseline"][d], result["candidate"][d]) for d in (0, 1, 10)
    ) and result["brier"]["candidate"] < min(result["brier"][k] for k in ("market", "baseline"))
    if probes is not None:
        result["settled_probes"] = len(probes)
        normal, fast = entry_rounds["candidate"], entry_rounds["accelerated"]
        result["added"] = summarize([v for s, v in fast.items() if s not in normal], origin)
        result["missed"] = summarize([v for s, v in normal.items() if s not in fast], origin)
        result["accelerated_passed"] = all(
            result["accelerated"][d]["trades"] > result["candidate"][d]["trades"]
            and acceptable(result["candidate"][d], result["accelerated"][d])
            for d in (0, 1, 10)
        )
    if audit:
        result["entry_calibration"] = calibration_summary(buckets)
    return result


def price_report(db, now):
    """Compare matched timestamps only, including rounds without any trades."""
    rows = list(db.execute(
        """SELECT s.*,p.up,p.eligible_side,g.official_outcome,g.settled_at
           FROM gate_price_forecasts p JOIN gate_shadow s USING(start,event_id,at)
           JOIN gate_public_rounds g USING(start,event_id)
           WHERE p.version=? AND s.version=? AND g.final_price_verified=1
             AND p.trained_through<p.at AND s.trained_through<s.at
             AND g.official_outcome IN ('Up','Down')
             AND g.settled_at BETWEEN g.start+300 AND ? ORDER BY s.start,s.at""",
        (gate_price_model.VERSION, VERSION, now)))
    first = [next(group) for _, group in groupby(rows, key=lambda r: r["start"])]
    stats = {"version": gate_price_model.VERSION, "rounds": len(first), "passed": False}
    if not first:
        return stats
    for key, name in (("market", "market"), ("candidate", "incumbent"), ("up", "price")):
        predictions = [(r[key], r["official_outcome"] == "Up") for r in first]
        stats[name] = {
            "hits": sum((p > .5) == y and p != .5 for p, y in predictions),
            "abstentions": sum(p == .5 for p, _ in predictions),
            "brier": sum((p - y)**2 for p, y in predictions) / len(first),
        }
    stats["opposite"] = sum((r["up"] - .5) * (r["candidate"] - .5) < 0 for r in first)
    incumbent = evaluate(db, rows, now)["candidate"]
    price_rows = (dict(r, candidate=r["up"], candidate_side=r["eligible_side"]) for r in rows)
    independent = evaluate(db, price_rows, now, independent=True)["candidate"]
    stats["incumbent"]["execution"] = incumbent
    stats["price"]["execution"] = independent
    stats["passed"] = (
        stats["price"]["brier"] < min(stats[k]["brier"] for k in ("market", "incumbent"))
        and all(acceptable(incumbent[d], independent[d]) for d in (0, 1, 10))
    )
    return stats


def calibration_report(db, now):
    rows = list(db.execute(
        """SELECT s.*,p.up,p.eligible_side,c.direction_up,c.confidence,c.entry_side,
                  g.official_outcome,g.settled_at
           FROM gate_price_adjusted c JOIN gate_price_forecasts p USING(start,event_id,at)
           JOIN gate_shadow s USING(start,event_id,at) JOIN gate_public_rounds g USING(start,event_id)
           WHERE c.version=? AND p.version=? AND s.version=? AND g.final_price_verified=1
             AND g.settlement IS NOT NULL AND c.calibrated_through<c.at
             AND p.trained_through<p.at AND s.trained_through<s.at
             AND g.official_outcome IN ('Up','Down')
             AND g.settled_at BETWEEN g.start+300 AND ? ORDER BY c.start,c.at""",
        (calibration.VERSION, gate_price_model.VERSION, VERSION, now)))
    return calibration_stats(db, rows, now)


def calibration_stats(db, rows, now):
    groups = [list(group) for _, group in groupby(rows, key=lambda r: r["start"])]
    result = {"version": calibration.VERSION, "rounds": len(groups), "passed": False}
    if not groups:
        return result
    first = [g[0] for g in groups]
    result["brier"] = {key: sum((r[key] - (r["official_outcome"] == "Up"))**2 for r in first) / len(first)
                       for key in ("market", "candidate", "up", "direction_up")}
    candidates = [r for g in groups if (r := next((x for x in g if x["eligible_side"]), None))]
    result["raw_candidates"] = n = len(candidates)
    result["adjusted_candidates"] = sum(any(r["entry_side"] for r in g) for g in groups)
    if n:
        hits = [r["eligible_side"] == r["official_outcome"].lower() for r in candidates]
        result["observed"] = sum(hits) / n
        for key, probs in (("raw", [max(r["up"], 1-r["up"]) for r in candidates]),
                           ("adjusted", [r["confidence"] for r in candidates])):
            result[key] = {"predicted": sum(probs) / n,
                           "brier": sum((p-y)**2 for p, y in zip(probs, hits)) / n}
    raw = (dict(r, candidate=r["up"], candidate_side=r["eligible_side"]) for r in rows)
    adjusted = (dict(r, candidate=r["confidence"] if r["up"] > .5 else 1-r["confidence"],
                     candidate_side=r["entry_side"]) for r in rows)
    result["incumbent"] = incumbent = evaluate(db, rows, now)["candidate"]
    result["v2"] = v2 = evaluate(db, raw, now, independent=True)["candidate"]
    result["calibrated"] = new = evaluate(db, adjusted, now, independent=True)["candidate"]
    result["passed"] = bool(n and result["adjusted"]["brier"] < result["raw"]["brier"]
                            and result["brier"]["direction_up"] < min(result["brier"][k]
                                for k in ("market", "candidate", "up"))
                            and all(acceptable(base[d], new[d]) for base in (incumbent, v2)
                                    for d in (0, 1, 10)))
    return result


def flow_report(db, now):
    coverage = db.execute("""SELECT count(*) samples,count(DISTINCT f.start) rounds,max(f.at) last_at,
        count(DISTINCT CASE WHEN g.final_price_verified=1 AND g.settlement IS NOT NULL
        AND g.official_outcome IN ('Up','Down') AND g.settled_at BETWEEN g.start+300 AND ?
        THEN f.start END) resolved
        FROM gate_spot_flow f JOIN gate_public_rounds g USING(event_id,start)
        WHERE f.version=? AND f.at<=?""", (now,spot_flow.VERSION,now)).fetchone()
    result = dict(coverage, version=spot_flow.VERSION, minimum=spot_flow.MIN_TRAINING)
    training = spot_flow.training_rows(db, now, gate_price_model.VERSION)
    result["training"] = {
        "rounds": len(training),
        "live": sum(r["origin"] == "live" for r in training),
        "history": sum(r["origin"] == "history" for r in training),
        "ready": len(training) >= spot_flow.MIN_TRAINING and len({r["official_outcome"] for r in training}) == 2,
    }
    rows = list(db.execute("""SELECT s.*,f.up,f.eligible_side,g.official_outcome,g.settled_at,
        c.direction_up,c.confidence,c.entry_side
        FROM gate_flow_forecasts f JOIN gate_shadow s USING(event_id,start,at)
        JOIN gate_price_adjusted c USING(event_id,start,at)
        JOIN gate_public_rounds g USING(event_id,start)
        WHERE f.version=? AND s.version=? AND c.version=?
          AND c.calibrated_through<f.at AND f.trained_through<f.at AND s.trained_through<f.at
          AND g.final_price_verified=1 AND g.settlement IS NOT NULL AND g.official_outcome IN ('Up','Down')
          AND g.settled_at BETWEEN g.start+300 AND ? ORDER BY f.start,f.at""",
        (spot_flow.VERSION, VERSION, calibration.VERSION, now)))
    first = [next(group) for _, group in groupby(rows, key=lambda r: r["start"])]
    result["predicted_rounds"] = len(first)
    if first:
        # Use each strategy's own stored timestamps. Dropping an earlier wallet
        # trigger for lack of simultaneous spot data would change the trade.
        result["brier"] = {k: sum((r[k]-(r["official_outcome"]=="Up"))**2 for r in first)/len(first)
                           for k in ("direction_up", "up", "market")}
        result["hits"] = {k: sum(r[k]!=.5 and (r[k]>.5)==(r["official_outcome"]=="Up") for r in first)
                          for k in ("direction_up", "up", "market")}
        price_rows = (dict(r, candidate=r["up"], candidate_side=r["eligible_side"]) for r in rows)
        result["flow_execution"] = evaluate(db, price_rows, now, independent=True)["candidate"]
        paired = {r["start"] for r in first}
        wallet = db.execute("""SELECT s.*,c.direction_up,c.confidence,c.entry_side,
            g.official_outcome,g.settled_at FROM gate_price_adjusted c
            JOIN gate_shadow s USING(event_id,start,at) JOIN gate_public_rounds g USING(event_id,start)
            WHERE c.version=? AND s.version=? AND c.calibrated_through<c.at AND s.trained_through<s.at
            ORDER BY c.start,c.at""", (calibration.VERSION, VERSION))
        wallet_rows = (dict(r, candidate=r["confidence"] if r["direction_up"]>.5 else 1-r["confidence"],
                            candidate_side=r["entry_side"]) for r in wallet if r["start"] in paired)
        result["wallet_replay"] = evaluate(db, wallet_rows, now, independent=True)["candidate"]
    return result


def report(db, now, *, audit=False):
    rows = db.execute(
        """SELECT s.*,g.official_outcome,g.settled_at,g.target,q.twap FROM gate_shadow s
        JOIN gate_public_rounds g USING(start,event_id)
        LEFT JOIN quotes q ON q.start=s.start AND q.at=s.at AND q.source='gate-preview'
        WHERE s.version=? AND g.final_price_verified=1
        AND g.official_outcome IN ('Up','Down') AND g.settled_at<=? ORDER BY s.start,s.at""",
        (VERSION, now),
    )
    probes = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_shadow_probe'").fetchone():
        probes = {row["start"]: row for row in db.execute(
            """SELECT p.* FROM gate_shadow_probe p JOIN gate_public_rounds g USING(start)
            WHERE p.version=? AND g.final_price_verified=1 AND g.official_outcome IN ('Up','Down')
            AND g.settled_at>=g.start+300 AND g.settled_at<=?""", (VERSION, now))}
    result = evaluate(db, rows, now, probes=probes, audit=audit)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_price_forecasts'").fetchone():
        result["independent"] = price_report(db, now)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_price_adjusted'").fetchone():
        result["calibration"] = calibration_report(db, now)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_spot_flow'").fetchone():
        result["spot_flow"] = flow_report(db, now)
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Gate 盘中双模型对照")
    parser.add_argument("--entry-calibration", action="store_true", help="按盘中时段核对保本线附近的概率")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        print(json.dumps(report(db, time.time(), audit=args.entry_calibration), indent=2))
