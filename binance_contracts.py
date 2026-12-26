"""Read-only Binance BTCUSDT 10-minute event-contract research rounds.

Binance event contracts have no public quote/order API. This module therefore
does NOT represent real Binance event-contract quotes: it reconstructs the
10-minute UTC-boundary rounds from Binance's BTCUSDT index ticks/archives,
uses the existing read-only index model for direction, and exposes an assumed
payout ratio (conservative 80%) for research display only. No orders, no
wallet, no credentials, no network writes.
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from . import binance_events as bn
from . import binance_intervals as intervals
from .binance_wave import Spot, MAX_AGE, us_open
from .signals import DIRECTIONS, MIN_SAMPLES, TARGET, accuracy

ROUND = 600
PAYOUT_RATIO = 0.80
PAYOUT_RANGE = (0.80, 0.85)
BACKFILL_DAYS = 14
FRESH = bn.FRESH
MODEL_TARGET = bn.TARGET
ROWS_LIMIT = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds(
 start INTEGER PRIMARY KEY,
 end INTEGER NOT NULL,
 entry REAL,
 entry_at REAL,
 settle REAL,
 settle_at REAL,
 actual TEXT,
 model_up REAL,
 model_side TEXT,
 model_hit INTEGER,
 source TEXT NOT NULL,
 updated_at REAL
);
CREATE INDEX IF NOT EXISTS rounds_end ON rounds(end);
CREATE TABLE IF NOT EXISTS wave_calls(
 start INTEGER PRIMARY KEY, captured REAL, side TEXT, reason TEXT, votes INTEGER, stage TEXT
);
CREATE VIEW IF NOT EXISTS aligned_rounds AS
 SELECT r.*, w.side AS wave_side, w.reason AS wave_reason, w.captured AS wave_at,
        w.votes AS wave_votes, w.stage AS wave_stage,
        CASE WHEN r.actual IN ('up','down') AND w.side IS NOT NULL THEN r.actual=w.side END AS wave_hit
 FROM rounds r LEFT JOIN wave_calls w USING(start)
 WHERE r.entry_at>=r.start AND r.entry_at<r.start+1
   AND (r.settle_at IS NULL OR (r.settle_at>=r.end AND r.settle_at<r.end+1));
"""


def _day_start(at):
    return int(at) // 86400 * 86400


class BinanceContracts:
    """Collect index-based 10m rounds; never opens a trade or calls a private API."""

    def __init__(self, path, archives=None, now=None):
        self.path = path.with_suffix(".binance-contracts.sqlite3")
        self.model_path = path.with_suffix(".binance.json")
        self.archives = Path(archives) if archives is not None else path.parent / "binance-index-archives"
        self.lock = threading.Lock()
        self.spot = Spot()
        self.macro = lambda: {}
        self.pending = None
        self.interval_pending = None
        self.interval_cache = None
        self.interval_error = None
        self.tick = None
        self.minute_prices = {}
        self.current = None
        self.error = "等待币安指数"
        self.model = None
        self.model_error = None
        self.now = time.time() if now is None else now
        self._load_model()
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA + intervals.SCHEMA)
            db.execute("INSERT OR IGNORE INTO interval_epoch VALUES (1,?)", (intervals.next_slot(self.now),))
            self._load_minute_prices(db)
            self._backfill(db)
            self._restore_current(db, self.now)
        self._review_cache = None

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def _load_model(self):
        try:
            self.model = bn.valid_model(json.loads(self.model_path.read_text()))
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            self.model = None
            self.model_error = f"缺少已核验模型，仅记录指数轮次（{exc}）"

    def _load_minute_prices(self, db):
        """Warm up the index feature window from the existing read-only Binance DB."""
        legacy = self.model_path.with_suffix(".sqlite3")
        if not legacy.is_file():
            return
        try:
            with closing(sqlite3.connect(f"file:{legacy.resolve()}?mode=ro", uri=True)) as src:
                rows = src.execute("SELECT t,price FROM opens WHERE t%60=0 ORDER BY t DESC LIMIT 720").fetchall()
            self.minute_prices = {int(t): float(p) for t, p in rows}
        except (sqlite3.Error, ValueError, TypeError):
            self.minute_prices = {}

    def _model_probability(self, start, prices=None):
        """Probability for a round starting at ``start``; uses only data through start-60."""
        if self.model is None:
            return None
        prices = self.minute_prices if prices is None else prices
        t = start - 60
        x = bn.features(prices, t)
        if x is None:
            return None
        try:
            value = float(bn.probability(self.model["weights"], x))
            return value if math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError, IndexError):
            return None

    @staticmethod
    def _side(model_up):
        if model_up is None or model_up == 0.5:
            return None
        return "up" if model_up > 0.5 else "down"

    @staticmethod
    def _actual(entry, settle):
        if entry is None or settle is None:
            return None
        if settle > entry:
            return "up"
        if settle < entry:
            return "down"
        return "tie"

    def _backfill(self, db):
        if not self.archives.is_dir() or self.model is None:
            return
        if db.execute("SELECT count(*) FROM rounds").fetchone()[0]:
            return
        try:
            prices = bn.read_archives(self.archives)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return
        if not prices:
            return
        end = max(prices) + 60
        floor = max(self.model["end"], end - BACKFILL_DAYS * 86400)
        start = (int(floor) + ROUND - 1) // ROUND * ROUND
        inserted = 0
        rows = []
        while start + ROUND <= end:
            entry = prices.get(start)
            settle = prices.get(start + ROUND)
            if entry is not None and settle is not None:
                model_up = self._model_probability(start, prices)
                side = self._side(model_up)
                actual = self._actual(entry, settle)
                hit = None if actual in (None, "tie") or side is None else int(side == actual)
                rows.append((start, start + ROUND, float(entry), float(start), float(settle),
                             float(start + ROUND), actual, model_up, side, hit, "archive", float(end)))
            start += ROUND
        if rows:
            db.executemany("INSERT OR IGNORE INTO rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.commit()
            inserted = len(rows)
        if inserted:
            self._review_cache = None

    def _restore_current(self, db, now=None):
        now = self.now if now is None else now
        row = db.execute(
            "SELECT * FROM aligned_rounds WHERE start<=? AND end>? LIMIT 1", (now, now)
        ).fetchone()
        if row is not None:
            self.current = dict(row)

    @staticmethod
    def _wave_stats(db):
        samples, hits = db.execute(
            "SELECT count(wave_hit),coalesce(sum(wave_hit),0) FROM aligned_rounds"
        ).fetchone()
        stats = accuracy(samples, hits)
        recent = db.execute(
            "SELECT end,wave_hit FROM aligned_rounds WHERE wave_hit IS NOT NULL ORDER BY end DESC LIMIT 3"
        ).fetchall()
        until = recent[0][0] + 1800 if len(recent) == 3 and all(not r[1] for r in recent) else 0
        return dict(samples=samples, hits=hits, accuracy=stats.accuracy, lower=stats.lower, until=until)

    def _boundary(self, start, price, at):
        # Settlement and next open share exactly the same index observation.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prev = db.execute("SELECT * FROM aligned_rounds WHERE end=? AND settle IS NULL", (start,)).fetchone()
            if prev:
                actual = self._actual(prev["entry"], price)
                side = prev["model_side"]
                hit = None if actual == "tie" or not side else int(side == actual)
                db.execute("UPDATE rounds SET settle=?,settle_at=?,actual=?,model_hit=?,updated_at=? WHERE start=?",
                           (price, at, actual, hit, at, prev["start"]))
            model = self._model_probability(start)
            db.execute("INSERT OR IGNORE INTO rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (start, start+ROUND, price, at, None, None, None, model, self._side(model), None, "live", at))
            snap = self.pending
            if snap and 0 < start - snap[0] <= MAX_AGE and all(
                0 < start - snap[1][key] <= MAX_AGE for key in ("at", "book_at")
            ):
                captured, f = snap
                reason = f["reason"]
                if us_open(start):
                    reason = "us_open"
                elif self._wave_stats(db)["until"] > start:
                    reason = "cooldown"
                call = (captured, None if reason else f["side"], reason,
                        f["count"], f["wave"]["stage"])
            else:
                call = (None, None, "stale", None, None)
            db.execute("INSERT OR IGNORE INTO wave_calls VALUES (?,?,?,?,?,?)", (start, *call))
            current = db.execute("SELECT * FROM aligned_rounds WHERE start=?", (start,)).fetchone()
        self._review_cache = None
        self.current = dict(current) if current else None

    def capture(self, now):
        # Depth and candles arrive independently of the index. Keep the newest
        # synchronized snapshot without depending on a browser or a final tick.
        end = intervals.next_slot(now)
        if end - now <= MAX_AGE:
            with self.lock:
                self._capture(now, end)
                self._prepare_interval(now, end)

    def _capture(self, now, end):
        if now >= end or (self.pending and self.pending[0] >= now):
            return
        snap = self.spot.snapshot(now, self.macro(), 0, limit=0)
        if snap["fresh"] and all(0 < end - snap[k] <= MAX_AGE for k in ("at", "book_at")):
            self.pending = now, snap

    def _intervals(self, now):
        key = intervals.slot(now-1)
        if not self.interval_cache or self.interval_cache[0] != key:
            with closing(self.connect()) as db:
                self.interval_cache = key, intervals.review(db, now)
        return self.interval_cache[1]

    def _prepare_interval(self, now, end):
        if not self.tick or not 0 < end-now <= MAX_AGE or not 0 < end-self.tick[0] <= MAX_AGE:
            return
        if self.interval_pending and now <= self.interval_pending[1]:
            return
        f = self.pending[1] if self.pending and 0 < end-self.pending[0] <= MAX_AGE else {}
        if f and any(not 0 < end-f[k] <= MAX_AGE for k in ("at","book_at")):
            f = {}
        minute = (end-1)//60*60
        model = self._side(self._model_probability(minute+60))
        side, method = intervals.forecast(f, model, self.tick[1], self.minute_prices.get(minute))
        if side:
            caution = f.get("reason", "stale")
            if method != "wave" and caution == "location":
                # The non-wave candidate passed the extreme-zone gate; only the
                # wave direction was away from its entry extreme.
                caution = None
            if us_open(end):
                caution = "us_open"
            elif self._review_cache and self._review_cache[1]["wave"]["until"] > end:
                caution = "cooldown"
            self.interval_pending = (end, now, side, method, f.get("count"), caution)

    def observe(self, at, price, received=None):
        at, price = float(at), float(price)
        if not math.isfinite(price) or price <= 0 or not math.isfinite(at):
            return
        with self.lock:
            if self.tick is not None and at <= self.tick[0]:
                return
            self.tick = (at, price)
            self.error = None
            minute = int(at) // 60 * 60
            if at < minute+1 and minute not in self.minute_prices:
                self.minute_prices[minute] = price
                self.minute_prices = {t: p for t, p in self.minute_prices.items() if t >= minute-800*60}
            start = int(at) // ROUND * ROUND
            if self.current is None or start > self.current["start"]:
                self.current = dict(start=start, end=start+ROUND, entry=None, entry_at=None,
                                    model_up=None, model_side=None, wave_reason="boundary")
                self._review_cache = None
                if at < start+1:
                    try:
                        self._boundary(start, price, at)
                    except sqlite3.Error as exc:
                        self.error = f"币安轮次未保存（{exc}）"
            slot = intervals.slot(at)
            if at < slot+1:
                try:
                    with closing(self.connect()) as db, db:
                        intervals.record(db, slot, at, price, self.interval_pending)
                    self.interval_cache = None
                    self.interval_error = None
                except sqlite3.Error as exc:
                    self.interval_error = str(exc)
            end = intervals.next_slot(at)
            if end-at <= MAX_AGE:
                now = max(at, received if received is not None else at)
                self._capture(now, end)
                self._prepare_interval(now, end)

    def _review(self, db, now):
        total = db.execute("SELECT count(*) FROM aligned_rounds").fetchone()[0]
        scored = db.execute(
            """SELECT count(*),coalesce(sum(model_hit),0) FROM aligned_rounds
               WHERE actual IN ('up','down') AND model_hit IS NOT NULL"""
        ).fetchone()
        ties = db.execute("SELECT count(*) FROM aligned_rounds WHERE actual='tie'").fetchone()[0]
        resolved = db.execute("SELECT count(*) FROM aligned_rounds WHERE actual IN ('up','down')").fetchone()[0]
        by_side = {}
        for side in DIRECTIONS:
            n, h = db.execute(
                """SELECT count(*),coalesce(sum(model_hit),0) FROM aligned_rounds
                   WHERE actual IN ('up','down') AND model_hit IS NOT NULL AND model_side=?""",
                (side,),
            ).fetchone()
            a = accuracy(int(n), int(h))
            by_side[side] = {"samples": int(n), "hits": int(h), "accuracy": a.accuracy,
                             "lower": a.lower}
        a = accuracy(int(scored[0]), int(scored[1]))
        rows = db.execute("SELECT * FROM aligned_rounds ORDER BY start DESC LIMIT ?", (ROWS_LIMIT,)).fetchall()
        first, last = db.execute("SELECT min(start),max(end) FROM aligned_rounds").fetchone()
        return {
            "wave": self._wave_stats(db),
            "missing": db.execute("SELECT count(*) FROM rounds WHERE end<=? AND (settle_at IS NULL OR entry_at IS NULL OR entry_at<start OR entry_at>=start+1 OR settle_at<end OR settle_at>=end+1)", (now,)).fetchone()[0],
            "total": int(total), "resolved": int(resolved), "ties": int(ties),
            "scored": int(scored[0]), "hits": int(scored[1]),
            "accuracy": a.accuracy, "lower": a.lower,
            "by_side": by_side,
            "rows": [dict(row) for row in rows],
            "row_limit": ROWS_LIMIT,
            "coverage": {"start": first, "end": last},
            "model_available": self.model is not None,
            "payout_ratio": PAYOUT_RATIO, "payout_range": list(PAYOUT_RANGE),
            "target": MODEL_TARGET, "minimum": MIN_SAMPLES,
            "source": "index-only research; no public Binance event-contract quote API",
        }

    def state(self, now=None, minutes=1, compact=False):
        now = time.time() if now is None else now
        with self.lock:
            bucket = int(now)//ROUND
            if not self._review_cache or self._review_cache[0] != bucket:
                with closing(self.connect()) as db:
                    self._review_cache = bucket, self._review(db, now)
            review = self._review_cache[1]
            sequence = self._intervals(now)
            latest = sequence["rows"][0] if sequence["rows"] else None
            expected = intervals.slot(now)
            pending = self.interval_pending
            schedule = dict(sequence, next_at=intervals.next_slot(now), slot=expected,
                            pending=pending[2] if pending and pending[0]==intervals.next_slot(now) else None,
                            error=self.interval_error,
                            current=latest if latest and latest["start"] == expected else None)
            if compact:
                schedule["rows"] = sequence["rows"][:12]
            tick = self.tick
            current = dict(self.current) if self.current else None
            ref = self.minute_prices.get(int(now)//60*60)
            baseline = self._side(self._model_probability(int(now)//60*60+60))
            error = self.error
        if current is not None and tick is not None:
            current["current"] = tick[1]
            current["current_at"] = tick[0]
            current["remaining"] = max(0.0, float(current["end"]) - now)
            current["elapsed"] = max(0.0, min(float(ROUND), now - float(current["start"])))
            current["fresh"] = not error and -1 <= now - tick[0] < FRESH and now < current["end"]
        stats = review["wave"]
        wave = self.spot.snapshot(now, self.macro(), 3 if stats["until"] > now else 0,
                                  minutes, limit=55 if compact else 180)
        if current and current.get("fresh"):
            schedule["preview"], schedule["method"] = intervals.forecast(wave, baseline, tick[1], ref)
        if compact:
            return dict(current=current, wave=wave, wave_review=stats, sequence=schedule)
        next_start = int(now) // ROUND * ROUND + ROUND
        return {
            "symbol": "BTCUSDT", "duration": ROUND,
            "payout_ratio": PAYOUT_RATIO, "payout_range": list(PAYOUT_RANGE),
            "official_api": False,
            "model_error": self.model_error if self.model is None else None,
            "error": error,
            "tick": None if tick is None else {"at": tick[0], "price": tick[1]},
            "current": current,
            "next_start": next_start,
            "review": review, "sequence": schedule, "wave": wave, "wave_review": stats,
            "note": "币安事件合约官方仅 App、无公开 API/盘口；本页用 Binance BTCUSDT 指数与 UTC 10 分钟边界做研究。"
                    "支付率 80% 为研究假设，不是真实报价。",
        }

    def run(self, stop):
        try:
            import websocket
        except ImportError:
            self.error = "缺少 websocket 依赖，币安事件合约面板未连接"
            return
        delay = 1
        while not stop.is_set():
            conn = None
            try:
                conn = websocket.create_connection(bn.STREAM, timeout=5)
                while not stop.is_set():
                    packet = json.loads(conn.recv())
                    at, price = bn.parse_tick(packet, time.time())
                    self.observe(at, price, time.time())
                    delay = 1
            except (websocket.WebSocketException, ValueError, TypeError, KeyError, OSError, ArithmeticError):
                with self.lock:
                    if not self.tick or time.time() - self.tick[0] >= FRESH:
                        self.error = "币安指数连接中断，正在重连"
                stop.wait(delay)
                delay = min(delay * 2, 30)
            finally:
                if conn is not None:
                    conn.close(timeout=0.2)


def main(argv=None):
    import argparse
    from .storage import DEFAULT_INDEX_DB

    parser = argparse.ArgumentParser(description="Binance 10m event-contract research state")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    obj = BinanceContracts(DEFAULT_INDEX_DB)
    print(json.dumps(obj.state(), ensure_ascii=False, indent=2) if args.json else obj.state()["note"])


if __name__ == "__main__":
    main()
