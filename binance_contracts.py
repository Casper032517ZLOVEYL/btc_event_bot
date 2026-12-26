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
        self.tick = None
        self.minute_prices = {}
        self.current = None
        self.error = "等待币安指数"
        self.model = None
        self.model_error = None
        self.now = time.time() if now is None else now
        self._load_model()
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)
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
            "SELECT * FROM rounds WHERE end>? ORDER BY start DESC LIMIT 1", (now,)
        ).fetchone()
        if row is not None and row["entry"] is not None:
            self.current = dict(row)

    def observe(self, at, price):
        """Consume one index tick; first tick at/after a UTC 10m boundary is the open."""
        at = float(at)
        price = float(price)
        if not math.isfinite(price) or price <= 0 or not math.isfinite(at):
            return
        with self.lock:
            if self.tick is not None and at <= self.tick[0]:
                return
            self.tick = (at, price)
            self.error = None
            minute = int(at) // 60 * 60
            if minute not in self.minute_prices:
                self.minute_prices[minute] = price
                keep = minute - 800 * 60
                self.minute_prices = {t: p for t, p in self.minute_prices.items() if t >= keep}
            start = int(at) // ROUND * ROUND
            if self.current is None or start > int(self.current["start"]):
                if self.current is not None and at >= int(self.current["end"]) and self.current.get("settle") is None:
                    self._settle(self.current, price, at)
                entry = self.minute_prices.get(start, price)
                entry_at = float(start) if start in self.minute_prices else at
                model_up = self._model_probability(start)
                side = self._side(model_up)
                self.current = dict(start=start, end=start + ROUND, entry=float(entry),
                                    entry_at=entry_at, settle=None, settle_at=None, actual=None,
                                    model_up=model_up, model_side=side, model_hit=None,
                                    source="live", updated_at=at)
                try:
                    with closing(self.connect()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            """INSERT OR IGNORE INTO rounds
                               (start,end,entry,entry_at,settle,settle_at,actual,model_up,model_side,
                                model_hit,source,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (start, start + ROUND, float(entry), entry_at, None, None, None,
                             model_up, side, None, "live", at),
                        )
                        db.commit()
                    self._review_cache = None
                except sqlite3.Error as exc:
                    self.error = f"币安轮次保存重试（{exc}）"

    def _settle(self, current, price, at):
        entry = float(current["entry"])
        actual = self._actual(entry, price)
        side = current.get("model_side")
        hit = None if actual == "tie" or side is None else int(side == actual)
        current.update(settle=float(price), settle_at=float(at), actual=actual,
                       model_hit=hit, updated_at=float(at))
        try:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE rounds SET settle=?,settle_at=?,actual=?,model_hit=?,updated_at=? WHERE start=?",
                    (float(price), float(at), actual, hit, float(at), int(current["start"])),
                )
                db.commit()
            self._review_cache = None
        except sqlite3.Error as exc:
            self.error = f"币安轮次结算重试（{exc}）"

    def _review(self, db, now):
        total = db.execute("SELECT count(*) FROM rounds").fetchone()[0]
        scored = db.execute(
            """SELECT count(*),coalesce(sum(model_hit),0) FROM rounds
               WHERE actual IN ('up','down') AND model_hit IS NOT NULL"""
        ).fetchone()
        ties = db.execute("SELECT count(*) FROM rounds WHERE actual='tie'").fetchone()[0]
        resolved = db.execute("SELECT count(*) FROM rounds WHERE actual IN ('up','down')").fetchone()[0]
        by_side = {}
        for side in DIRECTIONS:
            n, h = db.execute(
                """SELECT count(*),coalesce(sum(model_hit),0) FROM rounds
                   WHERE actual IN ('up','down') AND model_hit IS NOT NULL AND model_side=?""",
                (side,),
            ).fetchone()
            a = accuracy(int(n), int(h))
            by_side[side] = {"samples": int(n), "hits": int(h), "accuracy": a.accuracy,
                             "lower": a.lower}
        a = accuracy(int(scored[0]), int(scored[1]))
        rows = db.execute("SELECT * FROM rounds ORDER BY start DESC LIMIT ?", (ROWS_LIMIT,)).fetchall()
        first, last = db.execute("SELECT min(start),max(end) FROM rounds").fetchone()
        return {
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

    def state(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            with closing(self.connect()) as db:
                review = self._review(db, now)
            tick = self.tick
            current = dict(self.current) if self.current else None
            error = self.error
        if current is not None and tick is not None:
            current["current"] = tick[1]
            current["current_at"] = tick[0]
            current["remaining"] = max(0.0, float(current["end"]) - now)
            current["elapsed"] = max(0.0, min(float(ROUND), now - float(current["start"])))
            current["fresh"] = -1 <= now - tick[0] < FRESH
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
            "review": review,
            "note": "币安事件合约官方仅 App、无公开 API/盘口；本页用 Binance BTCUSDT 指数与 UTC 10 分钟边界做研究。"
                    "支付率 80% 为保守研究假设（实际约 80%–85%），不是真实报价。",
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
                    self.observe(at, price)
                    delay = 1
            except (websocket.WebSocketException, ValueError, TypeError, KeyError, OSError, ArithmeticError):
                with self.lock:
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
