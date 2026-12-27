"""Kronos zero-shot 10-minute direction shadow. Research only.

Runs the vendored Kronos-small model at whole 10-minute UTC boundaries, stores
its forecast and resolves the outcome from the existing Binance index rounds
ledger.  It never enters, alerts, pauses or changes the live V22/V23 strategy.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .signals import accuracy

VERSION = "kronos-small-shadow-1"
MODEL = "NeoQuasar/Kronos-small"
TOKENIZER = "NeoQuasar/Kronos-Tokenizer-base"
MODEL_ROOT = Path.home() / "Library/Application Support/BTCSignal/models"
LOOK = 512
PRED = 11
SAMPLES = 5
REQUIRED = 200
TARGET_LOWER = 0.60
WINDOW_SECONDS = 600
CAPTURE_BEFORE = 40.0
KLINES = "https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1m&limit=600"
NOTE = (
    "Kronos-small 零样本研究影子 · 每 10 分钟整点预测 · 仅记录方向与概率，"
    "不参与 V22 入场、提醒、暂停或旧账本；未达样本/命中门槛且不自动放行。"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS kronos_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kronos_predictions(
 start INTEGER PRIMARY KEY CHECK(start%600=0),
 version TEXT NOT NULL,
 captured REAL NOT NULL,
 decision_at REAL NOT NULL,
 last_bar INTEGER NOT NULL,
 samples INTEGER NOT NULL,
 up_probability REAL NOT NULL CHECK(up_probability BETWEEN 0 AND 1),
 side TEXT NOT NULL CHECK(side IN ('up','down')),
 predicted_close REAL,
 last_close REAL,
 pred_return REAL,
 inference_ms REAL,
 device TEXT,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL,
 entry REAL, entry_at REAL, settle REAL, settle_at REAL,
 actual TEXT, hit INTEGER
);
"""


def fetch_klines(timeout=8.0):
    """Fetch recent BTCUSDT 1m spot klines from Binance's public data host."""
    import urllib.request

    request = urllib.request.Request(KLINES, headers={"User-Agent": "btc-signal-kronos-shadow/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def parse_klines(rows, now):
    """Closed 1m spot bars keyed by open time; never use the forming candle."""
    out = {}
    for row in rows:
        try:
            t = int(row[0]) // 1000
            if t + 60 > now:
                continue
            o, h, l, c, v = (float(x) for x in row[1:6])
            quote = float(row[7])
        except (ValueError, TypeError, IndexError, KeyError):
            continue
        if not (0 < l <= min(o, c) <= max(o, c) <= h < 1e9) or v < 0 or quote < 0:
            continue
        out[t] = (t, o, h, l, c, v, quote, 0.0)
    return out


class KronosShadow:
    """Isolated Kronos research ledger; no live strategy writes."""

    def __init__(self, path, calls_path=None, now=None, poll=1.0, fetcher=None, predictor=None):
        path = Path(path)
        self.path = path.with_suffix(".kronos.sqlite3")
        self.calls_path = Path(calls_path) if calls_path is not None else path.with_suffix(".binance-contracts.sqlite3")
        self.poll = float(poll)
        self.lock = threading.Lock()
        self.error = None
        self.calls_error = None
        self.running = False
        self.started = threading.Event()
        self._explicit_now = now is not None
        self._now = time.time() if now is None else float(now)
        self._predictor = predictor
        self._fetcher = fetcher or fetch_klines
        self._attempt_slot = None
        self._attempt_at = 0.0
        self._init()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def _init(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.lock, closing(self.connect()) as db, db:
                db.executescript(SCHEMA)
                if self._explicit_now:
                    db.execute("INSERT OR IGNORE INTO kronos_meta VALUES ('started_at', ?)",
                               (repr(float(self._now)),))
        except sqlite3.Error as exc:
            self.error = f"init: {type(exc).__name__}: {exc}"

    def _mark_started(self, now=None):
        at = time.time() if now is None else float(now)
        try:
            with self.lock, closing(self.connect()) as db, db:
                db.execute("INSERT OR IGNORE INTO kronos_meta VALUES ('started_at', ?)", (repr(at),))
        except sqlite3.Error as exc:
            self.error = f"started_at: {type(exc).__name__}: {exc}"

    def _started_at(self):
        try:
            with closing(self.connect()) as db:
                row = db.execute("SELECT value FROM kronos_meta WHERE key='started_at'").fetchone()
            if row:
                return float(row[0])
        except (sqlite3.Error, ValueError, TypeError):
            pass
        return self._now if self._explicit_now else None

    # -- model and input ---------------------------------------------------

    def _ensure_model(self):
        if self._predictor is not None:
            return self._predictor
        import torch

        from .kronos_model import Kronos, KronosPredictor, KronosTokenizer

        tokenizer = KronosTokenizer.from_pretrained(str(MODEL_ROOT / "kronos-tokenizer-base"))
        model = Kronos.from_pretrained(str(MODEL_ROOT / "kronos-small"))
        model.eval()
        device = "mps" if torch.backends.mps.is_available() else "cpu"
        self._predictor = KronosPredictor(model, tokenizer, device=device, max_context=512)
        return self._predictor

    def _bars(self, xs, now):
        rows = self._fetcher()
        bars = parse_klines(rows, now)
        if any(t not in bars for t in xs):
            return None
        return bars

    def _predict_slot(self, start, now):
        xs = [start - 120 - 60 * (LOOK - 1 - i) for i in range(LOOK)]
        ys = [start - 60 + 60 * i for i in range(PRED)]
        bars = self._bars(xs, now)
        if bars is None:
            self.error = "spot klines insufficient for 512 closed bars"
            return False
        if self._predictor is None:
            self.error = "model not ready"
            return False
        import pandas as pd
        import torch

        rows = [bars[t] for t in xs]
        df = pd.DataFrame(
            [dict(open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5], amount=r[6]) for r in rows]
        )
        x_ts = pd.Series(pd.to_datetime(xs, unit="s", utc=True))
        y_ts = pd.Series(pd.to_datetime(ys, unit="s", utc=True))
        torch.manual_seed(20261227)
        t0 = time.time()
        outputs = self._predictor.predict_batch(
            [df] * SAMPLES, [x_ts] * SAMPLES, [y_ts] * SAMPLES,
            pred_len=PRED, T=1.0, top_p=0.9, sample_count=1, verbose=False,
        )
        elapsed = (time.time() - t0) * 1000.0
        ups = 0
        closes = []
        for out in outputs:
            close = out["close"].to_numpy()
            closes.append(float(close[-1]))
            if close[-1] > close[0]:
                ups += 1
        probability = ups / SAMPLES
        side = "up" if probability > 0.5 else "down"
        predicted = sorted(closes)[len(closes) // 2]
        last_close = float(rows[-1][4])
        device = getattr(self._predictor, "device", None)
        try:
            with self.lock, closing(self.connect()) as db, db:
                db.execute(
                    """INSERT OR IGNORE INTO kronos_predictions
                    (start,version,captured,decision_at,last_bar,samples,up_probability,side,
                     predicted_close,last_close,pred_return,inference_ms,device,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        int(start), VERSION, float(now), float(now), int(xs[-1]), SAMPLES, probability, side,
                        predicted, last_close, predicted / last_close - 1.0 if last_close else None,
                        round(elapsed, 1), str(device), float(now), float(now),
                    ),
                )
        except sqlite3.Error as exc:
            self.error = f"write: {type(exc).__name__}: {exc}"
            return False
        self.error = None
        return True

    # -- reconciliation and background loop --------------------------------

    def _reconcile(self, now):
        if not self.calls_path.is_file():
            self.calls_error = "index rounds ledger not found"
            return
        try:
            with closing(self.connect()) as own:
                pending = [
                    r[0]
                    for r in own.execute(
                        "SELECT start FROM kronos_predictions WHERE actual IS NULL AND start+600<=?",
                        (now,),
                    )
                ]
            if not pending:
                self.calls_error = None
                return
            with closing(sqlite3.connect(f"file:{self.calls_path.resolve()}?mode=ro", uri=True, timeout=1)) as src:
                marks = ",".join("?" for _ in pending)
                rows = src.execute(
                    f"SELECT start,entry,entry_at,settle,settle_at,actual FROM rounds WHERE start IN ({marks})",
                    pending,
                ).fetchall()
        except sqlite3.Error as exc:
            self.calls_error = f"{type(exc).__name__}: {exc}"
            return
        self.calls_error = None
        with closing(self.connect()) as db, db:
            for start, entry, entry_at, settle, settle_at, actual in rows:
                if actual not in ("up", "down", "tie"):
                    continue
                if actual in ("up", "down"):
                    row = db.execute("SELECT side FROM kronos_predictions WHERE start=?", (start,)).fetchone()
                    hit = int(row[0] == actual) if row else None
                else:
                    hit = None
                db.execute(
                    """UPDATE kronos_predictions SET entry=?,entry_at=?,settle=?,settle_at=?,
                       actual=?,hit=?,updated_at=? WHERE start=?""",
                    (entry, entry_at, settle, settle_at, actual, hit, float(now), int(start)),
                )

    def sync(self, now=None):
        now = time.time() if now is None else float(now)
        try:
            with self.lock:
                self._reconcile(now)
        except sqlite3.Error as exc:
            self.error = f"sync: {type(exc).__name__}: {exc}"

    def tick(self, now):
        now = float(now)
        start = ((int(now) // WINDOW_SECONDS) + 1) * WINDOW_SECONDS
        if not 5 <= start - now <= CAPTURE_BEFORE:
            return False
        try:
            with closing(self.connect()) as db:
                if db.execute("SELECT 1 FROM kronos_predictions WHERE start=?", (start,)).fetchone():
                    return False
        except sqlite3.Error as exc:
            self.error = f"read: {type(exc).__name__}: {exc}"
            return False
        if self._attempt_slot == start and now - self._attempt_at < 2.0:
            return False
        self._attempt_slot, self._attempt_at = start, now
        return self._predict_slot(start, now)

    def run(self, stop):
        self.started.set()
        self.running = True
        self._mark_started()
        try:
            self._ensure_model()
        except Exception as exc:  # noqa: BLE001 - research thread must not crash dashboard
            self.error = f"model: {type(exc).__name__}: {str(exc)[:160]}"
        while not stop.is_set():
            now = time.time()
            try:
                self.sync(now)
                if self._predictor is not None:
                    self.tick(now)
            except Exception as exc:  # noqa: BLE001
                self.error = f"loop: {type(exc).__name__}: {str(exc)[:160]}"
            stop.wait(self.poll)
        self.running = False

    # -- state -------------------------------------------------------------

    def state(self, now=None):
        now = time.time() if now is None else float(now)
        with closing(self.connect()) as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM kronos_predictions ORDER BY start DESC")]
        resolved = [r for r in rows if r["actual"] in ("up", "down") and r["hit"] is not None]
        samples = len(resolved)
        hits = sum(int(r["hit"]) for r in resolved)
        stats = vars(accuracy(samples, hits))
        brier = (
            sum((float(r["up_probability"]) - (1.0 if r["actual"] == "up" else 0.0)) ** 2 for r in resolved)
            / samples
            if samples
            else None
        )
        pending = sum(1 for r in rows if r["actual"] is None)
        ties = sum(1 for r in rows if r["actual"] == "tie")
        latest = rows[0] if rows else None
        started = self._started_at()
        ready = bool(samples >= REQUIRED and (stats.get("lower") or 0) >= TARGET_LOWER)
        return dict(
            version=VERSION,
            model=MODEL,
            tokenizer=TOKENIZER,
            lookback=LOOK,
            forecast_minutes=PRED,
            samples_per_forecast=SAMPLES,
            horizon_seconds=WINDOW_SECONDS,
            shadow_only=True,
            release=False,
            required=REQUIRED,
            target_lower=TARGET_LOWER,
            started=bool(started),
            started_at=started,
            running=self.running,
            status="shadow" if self.running or rows else "starting",
            error=self.error,
            calls_error=self.calls_error,
            device=getattr(self._predictor, "device", None),
            samples=stats["samples"],
            hits=stats["hits"],
            accuracy=stats["accuracy"],
            lower=stats["lower"],
            brier=brier,
            total=len(rows),
            pending=pending,
            ties=ties,
            ready=ready,
            latest=latest,
            coverage=dict(resolved=samples, pending=pending, ties=ties, total=len(rows)),
            note=NOTE,
            updated_at=float(now),
        )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", action="store_true")
    args = parser.parse_args()
    from .storage import DEFAULT_INDEX_DB

    shadow = KronosShadow(DEFAULT_INDEX_DB)
    print(json.dumps(shadow.state(), ensure_ascii=False, indent=2) if args.state else shadow.state()["note"])
