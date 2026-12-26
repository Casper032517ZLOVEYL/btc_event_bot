"""BTCUSDT index-only reference for a 10-minute Binance event. No trading access."""

import csv
import hashlib
import io
import json
import math
import os
import sqlite3
import time
import zipfile
from collections import deque
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from threading import Lock

from .signals import Example, accuracy, fit, probability

STREAM = "wss://fstream.binance.com/market/ws/btcusdt@markPrice@1s"
VERSION = "btc-index-10m-v1"
FRESH = 6
LAGS = 10
MIN_CHECKS = 100
TARGET = 0.90
FILTER_QUANTILE = 0.85
DURATION = 600
DAILY_LIMIT = 2
DAY_SECONDS = 86400
BEIJING_OFFSET = 8 * 3600
DAILY_ENTRY = "daily-90-entry"
SIDES = ("up", "down")


def price(value):
    amount = float(value)
    if isinstance(value, bool) or not 0 < amount < 100_000_000:
        raise ValueError("指数价格无效")
    return amount


def parse_tick(packet, now):
    if (
        not isinstance(packet, dict)
        or packet.get("e") != "markPriceUpdate"
        or packet.get("s") != "BTCUSDT"
        or packet.get("st", 1) != 1
        or type(packet.get("E")) is not int
    ):
        raise ValueError("币安行情与 BTCUSDT 不匹配")
    at = packet["E"] / 1000
    if not -1 <= now - at < FRESH:
        raise ValueError("币安行情时间无效")
    # i is the underlying index. p is the perpetual's mark price.
    return at, price(packet["i"])


def read_archives(root):
    raw = {}
    for file in sorted(Path(root).glob("*.sha")):
        date = file.stem
        data = file.with_suffix(".zip").read_bytes()
        name = f"BTCUSDT-1m-{date}"
        if file.read_text().strip().split() != [hashlib.sha256(data).hexdigest(), name + ".zip"]:
            raise ValueError(f"{date} 校验失败")
        with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(name + ".csv") as stream:
            for row in csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig")):
                ts = int(row["open_time"])
                if ts % 60000 or int(row["close_time"]) != ts + 59999:
                    raise ValueError("分钟线未对齐")
                if int(row["count"]) != 60:
                    continue
                p = price(row["open"])
                if raw.setdefault(ts // 1000, p) != p:
                    raise ValueError("同一分钟的指数价格冲突")
    return raw


def features(prices, t):
    try:
        path = [prices[t - i * 60] for i in range(LAGS + 1)]
    except KeyError:
        return None
    steps = [math.log(a / b) for a, b in zip(path, path[1:])]
    vol = max(1e-6, math.sqrt(sum(x * x for x in steps) / LAGS))

    def move(n):
        return sum(steps[:n]) / (math.sqrt(n) * vol)

    width = max(path) - min(path)
    loc = (2 * (path[0] - min(path)) / width - 1) if width else 0.0
    return (
        move(1),
        move(3),
        move(5),
        move(10),
        loc,
        move(1) * min(2, vol * 1500),
        move(5) * abs(move(5)) / 3,
    )


def examples(prices, begin, end, stride=60):
    # Decision at minute t. Reference entry is the next minute open, exit 600s later.
    for t in range(begin, end - 60 - DURATION, stride):
        x = features(prices, t)
        if x is None or any(s not in prices for s in range(t + 60, t + 61 + DURATION, 60)):
            continue
        a, b = prices[t + 60], prices[t + 60 + DURATION]
        yield Example(t, x, float(b > a) if a != b else 0.5)


def candidate(score, cutoffs):
    side = "up" if score > 0.5 else "down"
    return side if score != 0.5 and abs(score - 0.5) >= cutoffs[side] else None


def counts(rows, cutoffs):
    total = {k: [0, 0] for k in SIDES}
    next_at = 0
    for at, score, outcome in rows:
        if at < next_at or not (side := candidate(score, cutoffs)):
            continue
        total[side][0] += 1
        # Ties are conservatively counted as misses for either predicted direction.
        total[side][1] += int(outcome == float(side == "up"))
        next_at = at + DURATION
    return {k: asdict(accuracy(*values)) for k, values in total.items()}


def candidate_confidence(model, side):
    """Estimate success for the filtered side with a symmetric 100-observation prior."""
    stats = model["calibration"][side]
    return (stats["hits"] + 50) / (stats["samples"] + 100)


def passed(metrics):
    return metrics["samples"] >= MIN_CHECKS and (metrics["lower"] or 0) > TARGET


def beijing_day(at):
    return int((at + BEIJING_OFFSET) // DAY_SECONDS) * DAY_SECONDS - BEIJING_OFFSET


def build(prices):
    start, end = min(prices), max(prices) + 60
    # The 42-day segment has already been compared across filters. It is historical.
    valid = end - 77 * 86400
    test = end - 42 * 86400
    if valid - start < 60 * 86400:
        raise ValueError("训练历史不足")
    train = list(examples(prices, start + LAGS * 60, valid, DURATION))
    if len(train) < 5000:
        raise ValueError("训练样本不足")
    # Symmetric up/down prior. A small historical drift should not veto a whole side.
    weights = fit(train, intercept=False)

    def score(begin, until):
        return [(e.at, probability(weights, e.features), e.outcome) for e in examples(prices, begin, until)]

    selection = score(valid, test)
    margins = sorted(abs(s - 0.5) for _, s, _ in selection)
    if len(margins) < 1000:
        raise ValueError("校准样本不足")
    # Fixed policy: retain the strongest 15% of calibration scores across both sides.
    cutoffs = dict.fromkeys(SIDES, margins[int(len(margins) * FILTER_QUANTILE)])
    calibrated = counts(selection, cutoffs)
    if min(m["samples"] for m in calibrated.values()) < MIN_CHECKS:
        raise ValueError("缺少同方向验证样本")
    holdout = counts(score(test, end), cutoffs)
    return dict(
        version=VERSION,
        start=start,
        end=end,
        valid_start=valid,
        test_start=test,
        training=len(train),
        minutes=len(prices),
        weights=weights,
        quantile=FILTER_QUANTILE,
        cutoffs=cutoffs,
        calibration=calibrated,
        holdout=holdout,
    )


def save_model(root, path):
    result = build(read_archives(root))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, allow_nan=False, indent=2))
    os.replace(tmp, path)
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS opens(t INTEGER PRIMARY KEY,price REAL NOT NULL);
CREATE TABLE IF NOT EXISTS predictions(
    run TEXT NOT NULL, t INTEGER NOT NULL, side TEXT NOT NULL, reference REAL,
    result INTEGER, PRIMARY KEY(run,t));
CREATE TABLE IF NOT EXISTS published(
    run TEXT NOT NULL, t INTEGER NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY(run,t), FOREIGN KEY(run,t) REFERENCES predictions(run,t));
CREATE INDEX IF NOT EXISTS published_kind_time ON published(kind,t);
"""


def valid_model(model):
    if (
        model["version"] != VERSION
        or len(model["weights"]) != 8
        or not all(math.isfinite(w) for w in model["weights"])
    ):
        raise ValueError("币安模型版本或参数无效")
    if not model["start"] < model["valid_start"] < model["test_start"] < model["end"]:
        raise ValueError("分段边界无效")
    for side in SIDES:
        if not 0 <= model["cutoffs"][side] <= 0.5:
            raise ValueError("筛选阈值无效")
        for group in ("calibration", "holdout"):
            m = model[group][side]
            if not 0 <= m["hits"] <= m["samples"] or m != asdict(accuracy(m["samples"], m["hits"])):
                raise ValueError("校验统计不一致")
    return model


def total_metrics(group):
    return asdict(accuracy(sum(m["samples"] for m in group.values()), sum(m["hits"] for m in group.values())))


class BinanceEvents:
    """Only observed first-second index ticks may open/settle a directional check."""

    def __init__(self, path):
        self.path = path.with_suffix(".binance.sqlite3")
        self.lock = Lock()
        self.tick = None
        self.ticks = deque(maxlen=330)
        self.prices = {}
        self.forecast = None
        self.last_check = None
        self.eligible = None
        self.error = "等待币安指数"
        self.model = None
        self.report = None
        self.daily_entries = []
        try:
            raw = path.with_suffix(".binance.json").read_bytes()
            self.model = valid_model(json.loads(raw))
            self.run_id = hashlib.sha256(raw).hexdigest()
            with closing(sqlite3.connect(self.path)) as db:
                db.executescript(SCHEMA)
                self.prices = dict(db.execute("SELECT t,price FROM opens ORDER BY t DESC LIMIT 12"))
                self._report(db)
                self._load_daily_entries(db, time.time())
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            print(f"币安模型暂不可用（{exc}）", flush=True)
            self.model = None

    def _report(self, db):
        forward = {s: asdict(accuracy(0, 0)) for s in SIDES}
        for side, n, hits in db.execute(
            """SELECT side,count(*),sum(result) FROM predictions
                WHERE run=? AND result IS NOT NULL GROUP BY side""",
            (self.run_id,),
        ):
            forward[side] = asdict(accuracy(n, hits))
        hold = self.model["holdout"]
        self.report = dict(
            overall=total_metrics(hold),
            up=hold["up"],
            down=hold["down"],
            forward=total_metrics(forward),
            test_start=self.model["test_start"],
            test_end=self.model["end"],
            target=TARGET,
            minimum=MIN_CHECKS,
            quantile=self.model.get("quantile"),
        )
        self.allowed = {
            s: all(passed(g[s]) for g in (self.model["calibration"], hold, forward)) for s in SIDES
        }

    def _load_daily_entries(self, db, now):
        self.daily_entries = db.execute(
            """SELECT t+60,side FROM published JOIN predictions USING(run,t)
               WHERE kind=? AND t>=? ORDER BY t""",
            (DAILY_ENTRY, beijing_day(now) - 60),
        ).fetchall()

    def _publish_entry(self, db, t):
        # Apply the cap to both publication and reference-entry dates.
        publish_day = beijing_day(t)
        entry_day = beijing_day(t + 60)
        for start in (publish_day, entry_day - 60):
            published = db.execute(
                """SELECT count(*) FROM published WHERE kind=? AND t>=? AND t<?""",
                (DAILY_ENTRY, start, start + DAY_SECONDS),
            ).fetchone()[0]
            if published >= DAILY_LIMIT:
                return False
        db.execute("INSERT INTO published VALUES (?,?,?)", (self.run_id, t, DAILY_ENTRY))
        self._load_daily_entries(db, t)
        return True

    def _valid_at(self, now):
        return self.model["end"] <= now < self.model["end"] + 30 * 86400

    def _minute(self, t, p):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO opens VALUES (?,?)", (t, p))
            db.execute("DELETE FROM opens WHERE t<?", (t - 1200,))
            self.prices = dict(
                db.execute("SELECT t,price FROM opens WHERE t BETWEEN ? AND ?", (t - (LAGS + 1) * 60, t))
            )
            db.execute(
                "UPDATE predictions SET reference=? WHERE run=? AND t=? AND reference IS NULL",
                (p, self.run_id, t - 60),
            )
            db.execute(
                """UPDATE predictions SET result=CASE WHEN (side='up' AND ?>reference)
                        OR (side='down' AND ?<reference) THEN 1 ELSE 0 END
                        WHERE run=? AND t=? AND reference IS NOT NULL AND result IS NULL
                        AND (SELECT count(*) FROM opens WHERE t BETWEEN ? AND ? AND t%60=0)=?""",
                (p, p, self.run_id, t - 60 - DURATION, t - DURATION, t, DURATION // 60 + 1),
            )
            self._report(db)
            self.forecast = None
            self.last_check = t
            self.eligible = None
            x = features(self.prices, t)
            if x is None or t < self.model["end"]:
                return
            side = candidate(probability(self.model["weights"], x), self.model["cutoffs"])
            if not side:
                return
            if db.execute(
                "SELECT 1 FROM predictions WHERE run=? AND t>? AND t<?", (self.run_id, t - DURATION, t)
            ).fetchone():
                return
            inserted = db.execute(
                "INSERT OR IGNORE INTO predictions(run,t,side) VALUES (?,?,?)", (self.run_id, t, side)
            )
            if not inserted.rowcount or not self._valid_at(t + 60 + DURATION):
                return
            confidence = candidate_confidence(self.model, side)
            if confidence <= .5:
                return
            self.forecast = dict(side=side, confidence=confidence, valid_until=t+60,
                                 end=t+60+DURATION)
            if self.allowed[side]:
                if self._publish_entry(db, t):
                    self.eligible = side

    def observe(self, packet, now):
        at, p = parse_tick(packet, now)
        with self.lock:
            if self.tick and at <= self.tick[0]:
                return
            if not self.tick or at - self.tick[0] >= FRESH:
                self.ticks.clear()
                self.forecast = None
                self.eligible = None
            self.tick = (at, p)
            self.ticks.append(self.tick)
            self.error = None
            t = int(at) // 60 * 60
            if self.model and at < t + 1 and self.last_check != t:
                try:
                    self._minute(t, p)
                except sqlite3.Error as exc:
                    self.eligible = None
                    self.forecast = None
                    self.last_check = None
                    print(f"币安验证暂停（{exc}）", flush=True)

    def state(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            state = dict(report=self.report, reason=self.error or "币安指数已过期，等待更新", direction=None)
            if self.model:
                day = beijing_day(now)
                entries = [
                    dict(reference_at=t, side=side)
                    for t, side in self.daily_entries if day <= t < day + DAY_SECONDS
                ]
                state["daily"] = dict(limit=DAILY_LIMIT, entries=entries)
            if self.error or not self.tick or not -1 <= now - self.tick[0] < FRESH:
                return state
            at, p = self.tick

            def move(lag):
                prior = next(
                    (v for ts, v in reversed(self.ticks) if at - lag - 3 < ts <= at - lag + 0.4), None
                )
                return p - prior if prior else None

            one, five = move(60), move(300)
            state.update(at=at, expires_at=at + FRESH, price=p, change1=one, change5=five)
            if not self.model:
                state["reason"] = "缺少已核验模型，仅展示指数"
                return state
            if not self._valid_at(now):
                state["reason"] = "验证数据超出有效期"
                return state
            if self.forecast and self.last_check <= now < self.forecast["valid_until"]:
                state["forecast"] = self.forecast
            if self.eligible and self.last_check <= now < self.last_check + 60 and self.allowed[self.eligible]:
                state.update(direction=self.eligible, reference_at=self.last_check + 60,
                             reason="已通过同方向验证，仅供手动参考")
                return state
            if len(entries) >= DAILY_LIMIT:
                state["reason"] = "今日已发布两次入场提示"
            elif not any(self.allowed.values()):
                state["reason"] = (
                    f"历史验证的 95% 下限尚未超过 {TARGET:.0%}"
                    if not any(passed(self.model["holdout"][s]) for s in SIDES)
                    else "同方向校准或实时验证尚未达标"
                )
            else:
                state["reason"] = "等待通过验证的同向候选"
            return state

    def run(self, stop, on_index=None):
        try:
            import websocket
        except ImportError:
            return
        delay = 1
        while not stop.is_set():
            conn = None
            try:
                conn = websocket.create_connection(STREAM, timeout=5)
                while not stop.is_set():
                    packet = json.loads(conn.recv())
                    received = time.time()
                    if on_index:
                        on_index(*parse_tick(packet, received), received)
                    self.observe(packet, received)
                    delay = 1
            except (websocket.WebSocketException, ValueError, TypeError, KeyError, OSError, ArithmeticError):
                with self.lock:
                    self.forecast = None
                    self.error = "币安指数连接中断，正在重连"
                    self.eligible = None
                stop.wait(delay)
                delay = min(delay * 2, 30)
            finally:
                if conn is not None:
                    conn.close(timeout=0.2)


if __name__ == "__main__":
    import argparse
    from .storage import DEFAULT_INDEX_DB

    parser = argparse.ArgumentParser(description="按校验过的币安 BTCUSDT 指数归档构建时间留出报告")
    parser.add_argument("archives", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_INDEX_DB.with_suffix(".binance.json"))
    args = parser.parse_args()
    print(json.dumps(save_model(args.archives, args.output), indent=2))
