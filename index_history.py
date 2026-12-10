import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Lock

from .market import INDEX, FeedError, number, okx_rows, parse_index_candles
from .signals import HORIZON

DEFAULT_INDEX_DB = Path("btc_event_bot/data/btc-index.sqlite3")
PAGE = 300
MAX_HISTORY_DAYS = 90
SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    start INTEGER PRIMARY KEY,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS model (id INTEGER PRIMARY KEY CHECK(id = 1), report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
    time INTEGER PRIMARY KEY,
    direction TEXT NOT NULL,
    score REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS event_models (horizon INTEGER PRIMARY KEY, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_alerts (
    horizon INTEGER NOT NULL,
    time INTEGER NOT NULL,
    direction TEXT NOT NULL,
    score REAL NOT NULL,
    PRIMARY KEY (horizon, time)
);
INSERT OR IGNORE INTO event_models SELECT 600, report FROM model WHERE id = 1;
INSERT OR IGNORE INTO event_alerts SELECT 600, time, direction, score FROM alerts;
"""


class IndexHistory:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def insert(self, candles):
        with closing(self.connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO candles VALUES (?, ?, ?, ?, ?)", (
                (start, *candle) for start, candle in candles.items()
            ))

    def rows(self, start=0, end=10**12):
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT * FROM candles WHERE start >= ? AND start < ? ORDER BY start",
                (start, end)
            ).fetchall()

    def save_reports(self, reports):
        with closing(self.connect()) as db, db:
            db.executemany("INSERT OR REPLACE INTO event_models VALUES (?, ?)", reports.items())

    def reports(self):
        with closing(self.connect()) as db:
            return dict(db.execute("SELECT horizon, report FROM event_models"))

    def record_alert(self, timestamp: int, direction: str, score: float, horizon: int = HORIZON) -> bool:
        with closing(self.connect()) as db, db:
            return bool(db.execute(
                "INSERT OR IGNORE INTO event_alerts VALUES (?, ?, ?, ?)", (horizon, timestamp, direction, score)
            ).rowcount)


def minute_cutoff(now: float):
    return int(now) // 60 * 60


def latest_candles(cutoff: int):
    return parse_index_candles(okx_rows("index-candles", bar="1m", limit=125), cutoff, 121)


def index_quote():
    try:
        ticker, = okx_rows("index-tickers")
        if ticker["instId"] != INDEX:
            raise FeedError("OKX 返回的指数标的不匹配")
        return number(ticker["idxPx"], 0.01, 100_000_000), number(ticker["ts"], 1e12, 1e13) / 1000
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise FeedError(f"OKX 指数数据无法解析（{exc}）") from exc


def backfill(history: IndexHistory, days: int, progress=print):
    if not 1 <= days <= MAX_HISTORY_DAYS:
        raise ValueError(f"--days 须在 1 至 {MAX_HISTORY_DAYS} 之间")
    cutoff = minute_cutoff(time.time() - 5)
    first = cutoff - days * 86400
    known = {row[0] for row in history.rows(first, cutoff)}
    missing = [
        end for end in range(cutoff, first, -60 * PAGE)
        if any(t not in known for t in range(max(first, end - 60 * PAGE), end, 60))
    ]
    pace_lock = Lock()
    next_request = 0.0

    def page(end):
        nonlocal next_request
        error = None
        for _ in range(3):
            with pace_lock:
                time.sleep(max(0, next_request - time.monotonic()))
                next_request = time.monotonic() + 0.27
            try:
                raw = okx_rows("history-index-candles", bar="1m", limit=PAGE, after=end * 1000)
                return {start: value for start, value in parse_index_candles(raw, end, PAGE).items()
                        if start >= first}
            except (FeedError, KeyError, TypeError, ValueError, IndexError) as exc:
                error = exc
        return error

    failed = 0
    with ThreadPoolExecutor(max_workers=5) as pool:
        for i, result in enumerate(pool.map(page, missing), 1):
            if isinstance(result, Exception):
                failed += 1
                progress(f"第 {i} 批暂不可用（{result}）")
            else:
                history.insert(result)
            if i == len(missing) or i % 10 == 0:
                progress(f"OKX 历史分钟线 {i}/{len(missing)} 批")
    return first, cutoff, len(history.rows(first, cutoff)), failed
