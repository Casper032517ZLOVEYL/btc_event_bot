"""Collect public Gate BTC TWAP snapshots and pair them with official results."""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from threading import Event, Lock
from urllib.parse import urlencode

from .gate_twap import COVERAGE, MIN_ROUNDS, MODEL_STAGES, PERIOD, STAGES, TWAP_WINDOW, Quote, decimal, stored, winner
from .market import TWAP_SOURCE, FeedError, request_json
from .signals import Example, accuracy, clamp_unit, fit, log_ratio, probability

GATE = "https://www.gate.com/apiw/v2"
LIST = "/market_futures/contract_events/list"
QUOTE_REFRESH = 1
PAYOUT_REFRESH = 5
PAYOUT_EDGE_REFRESH = 3
SETTLEMENT_REFRESH = 20
SETTLEMENT_FAST_REFRESH = 5
SETTLEMENT_FAST_WINDOW = 90
BUDGET = Decimal(5)
BOOK_MAX_AGE = 10
FEED_ERRORS = (FeedError, sqlite3.Error, ValueError, KeyError, TypeError)
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_public_rounds (
    event_id TEXT PRIMARY KEY,
    start INTEGER NOT NULL UNIQUE,
    market_id TEXT NOT NULL UNIQUE,
    target TEXT NOT NULL,
    settlement TEXT,
    settled_at INTEGER,
    final_price_verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gate_public_quotes (
    event_id TEXT NOT NULL REFERENCES gate_public_rounds(event_id),
    at INTEGER NOT NULL,
    stage TEXT NOT NULL,
    twap TEXT NOT NULL,
    up_ask TEXT NOT NULL,
    down_ask TEXT NOT NULL,
    PRIMARY KEY (event_id, at)
);
CREATE INDEX IF NOT EXISTS gate_public_quotes_latest ON gate_public_quotes(at DESC);
CREATE TABLE IF NOT EXISTS gate_public_previews (
    event_id TEXT NOT NULL REFERENCES gate_public_rounds(event_id),
    at INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (event_id, at)
);
CREATE TABLE IF NOT EXISTS gate_replay_report (id INTEGER PRIMARY KEY CHECK (id=1), payload TEXT NOT NULL);
"""


def gate_time(value):
    parsed = datetime.fromisoformat(value)
    return int(parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp())


def identifier(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 24:
        raise ValueError("Gate 事件标识无效")
    return value


def unpack_event(event):
    interval = event["recurring_interval_info"]
    market, = event["markets"]
    prefix = "btc-updown-5m-"
    slug = event["slug"]
    start = gate_time(event["start_time"])
    if (slug != prefix + str(start) or start % PERIOD or start + PERIOD != event["end_date"]
            or event["price_type"] != "TWAP" or interval["interval"] != "5m"
            or interval["is_twap_source"] is not True or market["resolution_source"] != TWAP_SOURCE
            or market["outcomes"] != ["Up", "Down"]):
        raise ValueError("返回市场与 Gate BTC 5 分钟 TWAP 不匹配")
    return identifier(event["id"]), start, identifier(market["id"]), market


def fetch_data(route, **params):
    raw = request_json(f"{GATE}{route}?{urlencode({**params, 'sub_website_id': 0})}")
    if not isinstance(raw, dict) or raw.get("code") != 0 or not isinstance(raw.get("data"), dict):
        raise FeedError("Gate 网页行情响应格式异常")
    return raw["data"]


def official_final_price(market, target, outcome):
    try:
        price = decimal(market.get("final_price"), "Gate 最终 TWAP")
    except ValueError:
        return None
    return price if winner(target, price) == outcome else None


def validate_book(book, condition, token, now):
    stamp = int(book["timestamp"])
    if (book["market"] != condition or book["asset_id"] != token or
            not 0 <= now - stamp / 1000 <= BOOK_MAX_AGE):
        raise ValueError("Gate 盘口标的或时间戳不匹配")
    return stamp


def unit_cost(price, fee):
    return price + fee * price * (1 - price)


def preview_payout(price, fee, step, budget=BUDGET):
    lots = (budget / unit_cost(price, fee) / step).to_integral_value(rounding=ROUND_DOWN)
    return (lots * step).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def ask_levels(book):
    return sorted((decimal(row["price"], "卖价"), decimal(row["size"], "卖量")) for row in book["asks"])[:5]


def estimate_payout(book, *, condition, token, now, fee, step, min_quantity):
    validate_book(book, condition, token, now)
    return depth_payout(ask_levels(book), BUDGET, fee, step, min_quantity)


def depth_payout(levels, budget, fee, step, min_quantity):
    balance = budget
    shares = Decimal(0)
    for price, size in levels:
        if price >= 1:
            raise ValueError("Gate 盘口价格无效")
        cost = unit_cost(price, fee)
        lots = (min(size, balance / cost) / step).to_integral_value(rounding=ROUND_DOWN)
        filled = lots * step
        shares += filled
        balance -= filled * cost
    # Require liquidity close to the budget and the published six-share minimum.
    return shares if shares >= min_quantity and balance <= Decimal("0.01") else None


def market_preview(event, market):
    def book(side):
        return fetch_data("/event-contract/book", event_id=identifier(event["id"]),
                          market_id=identifier(market["id"]), outcome=side)

    with ThreadPoolExecutor(max_workers=3) as pool:
        up = pool.submit(book, "Up")
        down = pool.submit(book, "Down")
        fee_response = pool.submit(fetch_data, "/event-contract/fee/current")
    config = fee_response.result()
    if config.get("fee_type") != "UNIFIED":
        raise ValueError("Gate 当前手续费规则需要复核")
    fee = decimal(config["fee_rate"], "Gate 手续费系数", Decimal(0))
    step = decimal(market["order_amount_min_tick_size"], "数量步长")
    if fee > 1 or step > 1:
        raise ValueError("Gate 手续费系数或数量步长异常")
    min_quantity = max(Decimal(6), decimal(market["order_min_size"], "最小数量"))
    now = time.time()
    sides = {}
    for side, result, token in zip(("up", "down"), (up, down), market["clob_token_ids"], strict=True):
        book_data = result.result()
        stamp = validate_book(book_data, market["condition_id"], token, now)
        levels = ask_levels(book_data)
        if not levels:
            return None
        price, size = levels[0]
        if price >= 1:
            raise ValueError("Gate 卖一价无效")
        payout = preview_payout(price, fee, step)
        if not payout:
            return None
        depth = estimate_payout(book_data, condition=market["condition_id"], token=token, now=now,
                                fee=fee, step=step, min_quantity=min_quantity)
        sides[side] = {"book_at_ms": stamp, "price": stored(price), "size": stored(size),
                       "payout": stored(payout), "depth_payout": stored(depth) if depth else None,
                       "asks": [tuple(map(stored, level)) for level in levels],
                       "available": payout >= min_quantity and depth is not None and depth >= payout}
    if abs(sides["up"]["book_at_ms"] - sides["down"]["book_at_ms"]) > 3000:
        raise ValueError("Gate 双边盘口时间偏差过大")
    return {"version": 1, "cost": stored(BUDGET), "fee_coefficient": stored(fee), "quantity_step": stored(step),
            "min_quantity": stored(min_quantity), "sides": sides}


class GateSamples:
    def __init__(self, history, *, on_preview=None, on_preview_committed=None, on_settlement=None,
                 on_settlement_saved=None, on_live_quote=None):
        self.history = history
        self.on_preview = on_preview
        self.on_preview_committed = on_preview_committed
        self.on_settlement = on_settlement
        self.on_settlement_saved = on_settlement_saved
        self.on_live_quote = on_live_quote
        self._lock = Lock()
        self._market_lock = Lock()
        self._quote_lock = Lock()
        self._active = None
        self._next = None
        self._latest_event = None
        self._last_quote_request = 0
        self._last_preview_book = 0
        self._connection = {"at": None, "error": None}
        self._research_requested = Event()
        self.request_research()
        self._report = {}
        with closing(history.connect()) as db:
            db.executescript(SCHEMA)
            round_columns = {column[1] for column in db.execute("PRAGMA table_info(gate_public_rounds)")}
            if "official_outcome" not in round_columns:
                db.execute("ALTER TABLE gate_public_rounds ADD COLUMN official_outcome TEXT")
            if "final_price_verified" not in round_columns:
                db.execute("ALTER TABLE gate_public_rounds ADD COLUMN final_price_verified INTEGER NOT NULL DEFAULT 0")
            columns = {column[1] for column in db.execute("PRAGMA table_info(gate_public_quotes)")}
            for column in ("up_payout", "down_payout"):
                if column not in columns:
                    db.execute(f"ALTER TABLE gate_public_quotes ADD COLUMN {column} TEXT")

    def heartbeat(self, error=None):
        with self._lock:
            self._connection = {"at": time.time(), "error": error}

    def ingest(self, payload, now=None, *, payouts=(None, None), preview=None):
        now = int(time.time() if now is None else now)
        rows = payload["events"]
        if not isinstance(rows, list) or len(rows) > 8:
            raise ValueError("每次最多提交 8 条 Gate 事件")
        if not rows:
            return {"quotes": 0, "settlements": 0, "pending": self.pending(now)}
        added = paired = 0
        preview_changed = False
        with closing(self.history.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for event in rows:
                event_id, start, market_id, market = unpack_event(event)
                if event["closed"] is True and market["closed"] is True:
                    outcome = market.get("winning_outcome")
                    if outcome not in ("Up", "Down"):
                        raise ValueError("Gate 正式结算时间或官方结果无效")
                    target = decimal(market["price_to_beat"], "Gate 目标价")
                    price = official_final_price(market, target, outcome.lower())
                    timeline = {item["id"]: item for item in market["timeline"] if item["status"] == "done"}
                    if "RESOLVED" in timeline:
                        at = gate_time(timeline["RESOLVED"]["occurred_at"])
                    elif price is not None and "CLOSED" in timeline and (
                        gate_time(timeline["CLOSED"]["occurred_at"]) == start + PERIOD
                    ):
                        # The publication time is unknown. Record the first local confirmation for causal validation.
                        at = now
                    else:
                        continue
                    if not start + PERIOD <= at <= now:
                        raise ValueError("Gate 正式结算时间或官方结果无效")
                    self._round(db, event_id, start, market_id, target)
                    result = db.execute("SELECT official_outcome, settlement, final_price_verified "
                                        "FROM gate_public_rounds WHERE event_id=?", (event_id,)).fetchone()
                    if result["official_outcome"] is not None and result["official_outcome"] != outcome:
                        raise ValueError("Gate 官方结算方向冲突")
                    if price is not None:
                        if result["final_price_verified"] and Decimal(result["settlement"]) != price:
                            raise ValueError("Gate 官方最终 TWAP 冲突")
                        if not result["final_price_verified"]:
                            db.execute("UPDATE gate_public_rounds SET settlement=?,final_price_verified=1 WHERE event_id=?",
                                       (stored(price), event_id))
                    newly_paired = db.execute("UPDATE gate_public_rounds SET official_outcome=?,settled_at=? "
                                              "WHERE event_id=? AND official_outcome IS NULL",
                                              (outcome, at, event_id)).rowcount
                    paired += newly_paired
                    self.history.record_official_outcome(db, start, target, outcome.lower(), at, price)
                    if newly_paired and self.on_settlement_saved is not None:
                        self.on_settlement_saved(db, now)
                    continue
                at = payload.get("at", now)
                if (type(at) is not int or not start <= at < start + PERIOD or at > now
                        or event["closed"] is not False or market["closed"] is not False
                        or market["accepting_orders"] is not True):
                    continue
                raw_prices = ([preview["sides"][side]["price"] for side in ("up", "down")] if preview
                              else [market.get("best_ask"), market.get("best_ask_token1")])
                if any(price in (None, 0, "", "0") for price in
                       (market.get("price_to_beat"), market.get("crypto_current_price"), *raw_prices)):
                    continue
                target = decimal(market["price_to_beat"], "Gate 目标价")
                twap = decimal(market["crypto_current_price"], "当前 TWAP")
                up, down = (decimal(price, "盘口最优卖价") for price in raw_prices)
                if not all(0 < ask < 1 for ask in (up, down)):
                    raise ValueError("Gate 双边买入报价超出有效范围")
                stage = next(stage.key for stage in STAGES if stage.first <= at - start <= stage.last)
                self._round(db, event_id, start, market_id, target)
                if preview and stage != "final":
                    if self._record_preview(db, event_id, start, at, target, twap, preview):
                        preview_changed = True
                cashflows = tuple(stored(amount) if amount is not None else None for amount in payouts)
                prices = tuple(map(stored, (twap, up, down)))
                inserted = db.execute("INSERT OR IGNORE INTO gate_public_quotes "
                                      "(event_id,at,stage,twap,up_ask,down_ask,up_payout,down_payout) VALUES (?,?,?,?,?,?,?,?)",
                                      (event_id, at, stage, *prices, *cashflows)).rowcount
                added += inserted
                if not inserted and any(cashflows):
                    db.execute("UPDATE gate_public_quotes SET up_payout=coalesce(up_payout, ?), "
                               "down_payout=coalesce(down_payout, ?) WHERE event_id=? AND at=? "
                               "AND twap=? AND up_ask=? AND down_ask=?", (*cashflows, event_id, at, *prices))
        if preview_changed and self.on_preview_committed is not None:
            self.on_preview_committed()
        if paired:
            self.request_research()
            if self.on_settlement is not None:
                self.on_settlement()
        return {"quotes": added, "settlements": paired, "pending": self.pending(now)}

    def _record_preview(self, db, event_id, start, at, target, twap, preview):
        # A separate price poll may already occupy this second, and quotes
        # omits previews when neither side can fill at the best ask.
        payload = json.dumps({**preview, "observed_twap": stored(twap)}, allow_nan=False)
        saved = db.execute("INSERT OR IGNORE INTO gate_public_previews VALUES (?,?,?)",
                           (event_id, at, payload)).rowcount
        if not saved:
            return False
        up, down = (preview["sides"][side] for side in ("up", "down"))
        quote = Quote(start, at, target, twap, BUDGET, Decimal(up["payout"]), Decimal(down["payout"]),
                      "gate-preview", up["available"], down["available"])
        if up["available"] or down["available"]:
            self.history.record_preview(db, quote)
        return self.on_preview is not None and self.on_preview(db, event_id, quote, payload)

    @staticmethod
    def _round(db, event_id, start, market_id, target):
        db.execute("INSERT OR IGNORE INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                   (event_id, start, market_id, stored(target)))
        row = db.execute("SELECT * FROM gate_public_rounds WHERE event_id=?", (event_id,)).fetchone()
        if not row or row["start"] != start or row["market_id"] != market_id or Decimal(row["target"]) != target:
            raise ValueError("Gate 轮次、盘口标识或目标价发生冲突")

    def pending(self, now):
        with closing(self.history.connect()) as db:
            priority = []
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_paper_entries'").fetchone():
                priority = [row[0] for row in db.execute("""SELECT r.event_id FROM gate_public_rounds r
                    JOIN gate_paper_entries p USING (event_id) WHERE r.official_outcome IS NULL AND r.start<=?
                    ORDER BY r.start LIMIT 2""", (now - PERIOD,))]
            recent = [row[0] for row in db.execute("""SELECT event_id FROM gate_public_rounds
                WHERE official_outcome IS NULL AND start<=? ORDER BY start DESC LIMIT 4""", (now - PERIOD,))]
            return list(dict.fromkeys(priority + recent))[:4]

    def pending_final_price(self, now):
        with closing(self.history.connect()) as db:
            row = db.execute("""SELECT event_id FROM gate_public_rounds
                WHERE official_outcome IS NOT NULL AND final_price_verified=0 AND settled_at >= ?
                ORDER BY start LIMIT 1""", (now - 3 * PERIOD,)).fetchone()
        return [row[0]] if row else []

    def pending_latest(self, now):
        start = now // PERIOD * PERIOD - PERIOD
        with closing(self.history.connect()) as db:
            row = db.execute("SELECT event_id FROM gate_public_rounds WHERE start=? AND official_outcome IS NULL",
                             (start,)).fetchone()
        return [row[0]] if row else []

    def state(self):
        with self._lock:
            connection = self._connection
            report = self._report
        with closing(self.history.connect()) as db:
            rounds, settled = db.execute("SELECT count(*),count(official_outcome) FROM gate_public_rounds").fetchone()
            quotes, quoted, matched = db.execute("""SELECT count(*),count(DISTINCT event_id),
                count(DISTINCT CASE WHEN official_outcome IS NOT NULL THEN event_id END)
                FROM gate_public_quotes JOIN gate_public_rounds USING (event_id)""").fetchone()
            stages = {row[0]: row[1] for row in db.execute("""SELECT stage,count(DISTINCT event_id)
                FROM gate_public_quotes JOIN gate_public_rounds USING (event_id)
                WHERE official_outcome IS NOT NULL GROUP BY stage""")}
            latest = db.execute("""SELECT event_id, start, at, target, twap, up_ask, down_ask, official_outcome
                FROM gate_public_quotes JOIN gate_public_rounds USING(event_id) ORDER BY at DESC LIMIT 1""").fetchone()
            estimate = db.execute("""SELECT at, up_payout, down_payout FROM gate_public_quotes WHERE event_id=?
                AND (up_payout IS NOT NULL OR down_payout IS NOT NULL) ORDER BY at DESC LIMIT 1""",
                                  (latest["event_id"],)).fetchone() if latest else None
            replay = db.execute("SELECT payload FROM gate_replay_report WHERE id=1").fetchone()
            preview = db.execute("""SELECT p.event_id,p.at,r.start,r.target,r.official_outcome,p.payload
                FROM gate_public_previews p JOIN gate_public_rounds r USING(event_id)
                ORDER BY p.at DESC LIMIT 1""").fetchone()
            preview_rounds, preview_paired = db.execute("""SELECT count(DISTINCT event_id),
                count(DISTINCT CASE WHEN official_outcome IS NOT NULL THEN event_id END)
                FROM gate_public_previews JOIN gate_public_rounds USING(event_id)""").fetchone()
            final_prices, final_price_paired = db.execute("""SELECT count(*),
                count(CASE WHEN EXISTS (
                    SELECT 1 FROM rounds r JOIN quotes q USING(start) JOIN gate_public_previews p ON p.at=q.at
                    WHERE r.start=g.start AND r.official_settlement=g.settlement AND r.target=g.target
                    AND r.official_outcome=lower(g.official_outcome) AND p.event_id=g.event_id
                    AND q.source='gate-preview' AND q.cost='5' AND q.at-q.start BETWEEN 0 AND ?
                ) THEN 1 END)
                FROM gate_public_rounds g WHERE final_price_verified=1""", (PERIOD - TWAP_WINDOW - 1,)).fetchone()
        return {"connection": connection, "quotes": quotes, "quoted_rounds": quoted, "matched": matched,
                "settlements": settled, "pending": rounds - settled, "stages": stages,
                "latest": dict(latest) if latest else None, "estimate": dict(estimate) if estimate else None,
                "interval": QUOTE_REFRESH, "report": report, "preview_rounds": preview_rounds,
                "preview_paired": preview_paired,
                "final_prices": final_prices, "final_price_paired": final_price_paired,
                "preview": {"event_id": preview["event_id"], "at": preview["at"],
                            "start": preview["start"], "target": preview["target"],
                            "outcome": preview["official_outcome"], **json.loads(preview["payload"])} if preview else None,
                "replay": json.loads(replay[0]) if replay else None}

    def request_research(self):
        self._research_requested.set()

    def run_research(self, stop):
        while not stop.is_set():
            if not self._research_requested.wait(timeout=1) or stop.is_set():
                continue
            self._research_requested.clear()
            try:
                self.refresh_research()
            except (sqlite3.Error, ValueError) as exc:
                print(f"Gate 样本验证稍后重试（{exc}）", flush=True)
                if not stop.wait(5):
                    self.request_research()

    def refresh_research(self):
        with closing(self.history.connect()) as db:
            fee_ready = any(db.execute(COVERAGE, (stage.first, stage.last)).fetchone()[0] >= MIN_ROUNDS
                            for stage in MODEL_STAGES)
            first_observations = db.execute("""
                WITH first_times AS (
                    SELECT q.event_id, q.stage, min(q.at) AS first_at,
                           min(q.at) FILTER (WHERE q.up_payout IS NOT NULL OR q.down_payout IS NOT NULL) AS payout_at
                    FROM gate_public_rounds r JOIN gate_public_quotes q USING(event_id)
                    WHERE r.official_outcome IS NOT NULL AND q.stage IN ('open', 'middle')
                    GROUP BY q.event_id, q.stage
                )
                SELECT q.*, r.start, r.target, r.official_outcome, r.settled_at, f.first_at, f.payout_at
                FROM first_times f JOIN gate_public_rounds r USING(event_id)
                JOIN gate_public_quotes q ON q.event_id=f.event_id AND q.at IN (f.first_at, f.payout_at)
                ORDER BY r.start
            """).fetchall()
        rows = [row for row in first_observations if row["at"] == row["first_at"]]
        estimates = [row for row in first_observations if row["at"] == row["payout_at"]]
        report = {}
        for stage in MODEL_STAGES:
            samples = [row for row in rows if row["stage"] == stage.key]
            if len(samples) < MIN_ROUNDS:
                continue
            split = len(samples) * 3 // 4
            training = [self._example(row) for row in samples[:split] if row["settled_at"] < samples[split]["at"]]
            if len({sample.outcome for sample in training}) < 2:
                continue
            weights = fit(training)
            held_out = [self._example(row) for row in samples[split:]]
            scores = [probability(weights, row.features) for row in held_out]
            result = accuracy(len(scores), sum((score >= 0.5) == bool(row.outcome)
                                               for score, row in zip(scores, held_out)))
            paper_trades = 0
            paper_net = Decimal(0)
            for raw in estimates:
                if raw["stage"] != stage.key or raw["start"] < samples[split]["start"]:
                    continue
                row = self._example(raw)
                score = probability(weights, row.features)
                side = "up" if score >= 0.5 else "down"
                confidence = max(score, 1 - score)
                payout = raw[side + "_payout"]
                if payout is None or confidence < 0.60 or confidence <= float(BUDGET / Decimal(payout)) + 0.02:
                    continue
                paper_trades += 1
                paper_net += (Decimal(payout) if bool(row.outcome) == (side == "up") else 0) - BUDGET
            report[stage.key] = {"samples": result.samples, "hits": result.hits,
                                 "accuracy": result.accuracy, "lower": result.lower,
                                 "paper_trades": paper_trades, "paper_net": float(paper_net)}
        with self._lock:
            self._report = report
        if fee_ready:
            self.history.research()

    @staticmethod
    def _example(row):
        remaining = row["start"] + PERIOD - row["at"]
        gap = clamp_unit(log_ratio(float(row["twap"]), float(row["target"])) * 500)
        up, down = float(row["up_ask"]), float(row["down_ask"])
        features = (gap, remaining / PERIOD, gap * max(0, TWAP_WINDOW - remaining) / TWAP_WINDOW,
                    2 * down / (up + down) - 1)
        return Example(row["at"], features, float(row["official_outcome"] == "Up"))

    def active_id(self):
        with self._market_lock:
            now = int(time.time())
            if self._active and self._active["start_date"] <= now < self._active["end_date"]:
                return identifier(self._active["id"])
            if self._next and self._next["start_date"] <= now < self._next["end_date"]:
                self._active, self._next = self._next, None
                return self._active["id"]
            listed = fetch_data(LIST, version=20260918, market_type="all")["list"]
            self._active = next((row for row in listed if row["slug"] == "btc-updown-5m"
                                 and row["price_type"] == "TWAP" and row["start_date"] <= now < row["end_date"]), None)
            return identifier(self._active["id"]) if self._active else None

    def remember_next(self, event):
        start = event["end_date"]
        slug = f"btc-updown-5m-{start}"
        following = next((row for row in event.get("current_events", []) if row.get("event_slug") == slug), None)
        if following:
            event_id = identifier(following["event_id"])
            with self._market_lock:
                if time.time() < start:
                    self._next = {"start_date": start, "end_date": start + PERIOD, "id": event_id}

    def poll_quote(self, *, estimate=False):
        event_id = self.active_id()
        if not event_id:
            return
        requested = time.monotonic()
        started_at = time.time()
        event = None
        if estimate:
            with self._quote_lock:
                cached = self._latest_event
            if cached and cached[1]["id"] == event_id and 0 <= requested - cached[0] <= PAYOUT_EDGE_REFRESH:
                event = cached[1]
        if event is None:
            event = fetch_data("/event-contract/events/" + event_id)
        if event["id"] == event_id and not estimate and self.on_live_quote is not None:
            # A missing binary ask should not stop the direct TWAP readout.
            self.on_live_quote(event, started_at, time.time())
        if event["id"] != event_id or event["closed"] is not False:
            return
        if estimate:
            _, _, _, market = unpack_event(event)
            preview = market_preview(event, market)
            if preview:
                latest_book = max(record["book_at_ms"] for record in preview["sides"].values())
                payouts = tuple(Decimal(record["depth_payout"]) if record["depth_payout"] else None
                                for record in preview["sides"].values())
                with self._quote_lock:
                    if latest_book > self._last_preview_book:
                        self.ingest({"events": [event]}, payouts=payouts, preview=preview)
                        self._last_preview_book = latest_book
            return
        with self._quote_lock:
            if requested > self._last_quote_request:
                self.ingest({"events": [event]})
                self._last_quote_request = requested
                self._latest_event = time.monotonic(), event
                self.remember_next(event)

    def _run_quotes(self, stop, *, estimate):
        # Bound in-flight reads so a slow response does not delay every subsequent capture.
        tasks = set()
        retry_at = 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            while not stop.is_set():
                started = time.monotonic()
                elapsed = int(time.time()) % PERIOD
                edge = elapsed < 60
                interval = (PAYOUT_EDGE_REFRESH if edge else PAYOUT_REFRESH) if estimate else QUOTE_REFRESH
                for task in tuple(tasks):
                    if not task.done():
                        continue
                    tasks.remove(task)
                    try:
                        task.result()
                        if not estimate and started >= retry_at:
                            self.heartbeat()
                    except FEED_ERRORS as exc:
                        if not estimate:
                            self.heartbeat(str(exc))
                        if "HTTP 429" in str(exc):
                            retry_at = max(retry_at, started + 120)
                        elif not estimate:
                            retry_at = max(retry_at, started + 8)
                if started >= retry_at and len(tasks) < 2 and (not estimate or elapsed < PERIOD - TWAP_WINDOW):
                    tasks.add(pool.submit(self.poll_quote, estimate=estimate))
                stop.wait(max(0, interval - (time.monotonic() - started)))

    def run(self, stop):
        self._run_quotes(stop, estimate=False)

    def run_payouts(self, stop):
        self._run_quotes(stop, estimate=True)

    def run_settlements(self, stop):
        next_full_refresh = 0.0
        while not stop.is_set():
            started = time.monotonic()
            try:
                now = int(time.time())
                full_refresh = started >= next_full_refresh
                if full_refresh:
                    event_ids = self.pending(now) + self.pending_final_price(now)
                    next_full_refresh = started + SETTLEMENT_REFRESH
                elif now % PERIOD < SETTLEMENT_FAST_WINDOW:
                    event_ids = self.pending_latest(now)
                else:
                    event_ids = []
                for event_id in event_ids:
                    try:
                        event = fetch_data("/event-contract/events/" + event_id)
                        if event["id"] == event_id and event["closed"] is True:
                            self.ingest({"events": [event]})
                    except FEED_ERRORS as exc:
                        if "HTTP 429" in str(exc):
                            raise
            except FEED_ERRORS:
                stop.wait(120)
                continue
            until_full = max(0, next_full_refresh - time.monotonic())
            elapsed = time.time() % PERIOD
            until_fast = SETTLEMENT_FAST_REFRESH if elapsed < SETTLEMENT_FAST_WINDOW else PERIOD - elapsed
            stop.wait(min(until_full, until_fast))
