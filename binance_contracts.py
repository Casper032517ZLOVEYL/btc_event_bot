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
from contextlib import closing, contextmanager
from pathlib import Path

from . import binance_events as bn
from . import binance_intervals as intervals
from . import binance_direction as direction
from . import binance_reversal as reversal
from . import binance_v21 as trial
from . import binance_v22 as v22
from . import binance_v23 as v23
from .binance_wave import Spot, MAX_AGE, us_open
from .signals import DIRECTIONS, MIN_SAMPLES, TARGET, accuracy

ROUND = 600
PAYOUT_RATIO = reversal.PAYOUT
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
        self.entry_preview = None
        self.observation = None
        self.prepared_at = None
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
        self.calibration = reversal.load_calibration()
        self.v22_meta = None
        self.research_prior, self.recent_audit = v23.load_files()
        self.research_error = None
        self.trial_groups = trial.load_prior(self.now)
        self.history_ok = trial.history_passed() and bool(self.trial_groups)
        self.trial_final = None
        self.trial_error = None
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA + intervals.SCHEMA + reversal.SCHEMA + trial.SCHEMA + v23.SCHEMA)
            self.trial_risk = reversal.update_risk(db, self.now, trial=True)
            self.trial_setup = trial.get_preview(db, intervals.next_entry(self.now))
            self.trial_state = trial.report(db, self.now, self.history_ok)
            self.use_trial = self.trial_state["active"]
            self.risk = reversal.update_risk(db, self.now)
            self.groups = v22.live_groups(db, self.calibration, intervals.next_entry(self.now))
            self.v22_meta = v22.calibration_meta(db, self.calibration)
            db.execute("INSERT OR IGNORE INTO interval_epoch VALUES (1,?)", (intervals.next_slot(self.now),))
            db.execute("INSERT OR IGNORE INTO interval_epoch VALUES (2,?)", (intervals.next_slot(self.now),))
            preview = db.execute("SELECT * FROM interval_previews WHERE start=?",
                                 (intervals.next_entry(self.now),)).fetchone()
            self.entry_preview = tuple(preview) if preview else None
            self.setup = db.execute("SELECT * FROM interval_reversals WHERE start=?",
                                    (intervals.next_entry(self.now),)).fetchone()
            self._load_minute_prices(db)
            self._backfill(db)
            self._restore_current(db, self.now)
            self.cooldown_until = self._wave_stats(db)["until"]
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
            self.cooldown_until = self._wave_stats(db)["until"]
            snap = self.pending
            if snap and 0 < start - snap[0] <= MAX_AGE and all(
                0 < start - snap[1][key] <= MAX_AGE for key in ("at", "book_at")
            ):
                captured, f = snap
                reason = f["reason"]
                if us_open(start):
                    reason = "us_open"
                elif self.cooldown_until > start:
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
        # The matching closed candle or depth can arrive after the index.
        # Retry only inside the original 3-second window, with a tick from it.
        notice = intervals.next_entry(now) - intervals.NOTICE
        if notice <= now < notice + 3:
            with self.lock:
                if self.tick and self.tick[0] >= notice:
                    self._check_preview(now)
        end = intervals.next_capture(now)
        if end - now <= MAX_AGE:
            with self.lock:
                self._capture(now, end)
                self._prepare_interval(now, end)

    def _capture(self, now, end):
        if now >= end or (self.pending and self.pending[0] >= now):
            return
        snap = self.spot.snapshot(now, self.macro(), 0, limit=0)
        if snap["fresh"] and all(end - MAX_AGE <= snap[k] <= now for k in ("at", "book_at")):
            self.pending = now, snap
        else:
            self.pending = None

    def _intervals(self, now):
        key = int(now-1)//30
        if not self.interval_cache or self.interval_cache[0] != key:
            with closing(self.connect()) as db:
                results = intervals.review(db, now)
                try:
                    results["monitor"] = v23.diagnostics(db, now)
                    results["scores"] = v23.scores(db, now)
                except sqlite3.Error as exc:
                    self.research_error = str(exc)
                self.interval_cache = key, results
        return self.interval_cache[1]

    def research_snapshot(self, now):
        """Same target and cutoff for a V20 pre-check, even at half-minute slots."""
        end = intervals.next_entry(now)
        if not 0 < end-now <= MAX_AGE:
            return None
        with self.lock:
            tick = self.tick
            minute = (end-1)//60*60
            f = self.spot.snapshot(now, self.macro(), 0, limit=0)
            if (not tick or not f.get("fresh") or f.get("asof") != minute or
                    any(not end-MAX_AGE <= at <= now for at in (tick[0],f["at"],f["book_at"]))):
                return None
            p = self._model_probability(minute+60)
            q = direction.estimate(self.minute_prices, minute, f.get("direction_inputs"))
            side, _ = intervals.research(f, p, q, tick[1], self.minute_prices.get(minute))
            return dict(tick=dict(at=tick[0], price=tick[1]), wave=f,
                        target=dict(start=end, side=side, candidate_up=q, model_up=p,
                                    version=direction.VERSION))

    @contextmanager
    def _trial_writes(self, db, *, research=False):
        """Roll back failed shadow writes without losing a live simulation record."""
        db.execute("SAVEPOINT trial_writes")
        try:
            yield
        except (sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            db.execute("ROLLBACK TO trial_writes")
            if research:
                self.research_error = str(exc)
            else:
                self.trial_error = f"V21 验证异常（{exc}）"
        else:
            if research:
                self.research_error = None
            else:
                self.trial_error = None
        finally:
            db.execute("RELEASE trial_writes")

    def _watch_pause(self, now):
        # Observe completed minutes between entry checks too, including after a restart.
        if not self.risk["paused"] and not self.trial_risk["paused"]:
            return
        with self.spot.lock:
            bar = self.spot.features
            updated = self.spot.at
        if not bar or not 0 <= now-updated < MAX_AGE or not any(
                r["paused"] and bar["asof"] > r["asof"] for r in (self.risk,self.trial_risk)):
            return
        try:
            with closing(self.connect()) as db, db:
                observed = (bar["asof"], bar["loc"])
                risk = reversal.update_risk(db, now, observed)
                other = self.trial_risk
                with self._trial_writes(db):
                    other = reversal.update_risk(db, now, observed, trial=True)
            self.risk, self.trial_risk = risk, other
        except sqlite3.Error as exc:
            self.interval_error = str(exc)

    def _check_preview(self, now):
        start = intervals.next_entry(now)
        if not 0 <= now-(start-intervals.NOTICE) < 3:
            return
        if self.entry_preview and self.entry_preview[0] == start:
            return
        tick = self.tick
        if not tick or not 0 <= now-tick[0] < MAX_AGE:
            return
        snap = self.spot.snapshot(now, self.macro(), 0, limit=0)
        if not snap.get("fresh") or any(not 0 <= now-snap.get(k, 0) < MAX_AGE for k in ("at","book_at")):
            return
        minute = int(now)//60*60
        # At a whole minute the first index tick can precede the spot close.
        # Allow the rest of the notice window to supply the matching candle.
        if snap.get("asof") != minute:
            return
        baseline = self._side(self._model_probability(minute+60))
        side,method = intervals.eligible(snap, baseline, tick[1], self.minute_prices.get(minute),
                                         start, self.cooldown_until)
        try:
            with closing(self.connect()) as db, db:
                groups = v22.live_groups(db, self.calibration, start)
                decision = reversal.evaluate(
                    snap, self.risk, groups,
                    threshold=v22.THRESHOLD, window_days=v22.ROLLING_DAYS,
                )
                # Both simulations see the identical precheck before either EV filter.
                db.execute("BEGIN IMMEDIATE")
                trial_setup, stats = None, self.trial_state
                with self._trial_writes(db):
                    proposed = trial.preview(db, start, now, snap, tick[1], side,
                                             self.trial_risk, self.trial_groups)
                    stats = trial.report(db, now, self.history_ok)
                    trial_setup = proposed
                if self.use_trial:
                    approved = trial_setup and not trial_setup["reason"] and trial_setup["side"] == side and not self.risk["paused"]
                else:
                    approved = not decision["reason"] and decision["side"] == side
                if not approved:
                    side = method = None
                if side and (intervals.reversal_blocked(db, side, start)
                             or intervals.daily_cap_reached(db, start)):
                    side = method = None
                preview = intervals.freeze_preview(db,start,now,side,method)
                reversal.remember(db, start, now, snap, decision, preview[2])
                if preview[1] == now:
                    with self._trial_writes(db, research=True):
                        v23.observe(db, start, now, snap, decision, self.research_prior)
                setup = db.execute("SELECT * FROM interval_reversals WHERE start=?", (start,)).fetchone()
                self.v22_meta = v22.calibration_meta(db, self.calibration)
            self.interval_cache = None
            self.entry_preview, self.setup = preview, setup
            self.trial_setup, self.trial_state = trial_setup, stats
        except sqlite3.Error as exc:
            self.interval_error = str(exc)

    def _prepare_interval(self, now, end):
        if not self.tick or not 0 < end-now <= MAX_AGE or not end-MAX_AGE <= self.tick[0] <= now:
            return
        if self.prepared_at is not None and now <= self.prepared_at:
            return
        # The last synchronized snapshot wins, even if it revokes an earlier entry.
        self.prepared_at = now
        self.interval_pending = self.observation = None
        f = self.pending[1] if self.pending and 0 < end-self.pending[0] <= MAX_AGE else {}
        if f and any(not 0 < end-f[k] <= MAX_AGE for k in ("at","book_at")):
            f = {}
        minute = (end-1)//60*60
        reference = self.minute_prices.get(minute)
        baseline = self._model_probability(minute+60)
        candidate = direction.estimate(self.minute_prices, minute, f.get("direction_inputs"))
        side, method = intervals.eligible(f, self._side(baseline), self.tick[1], reference,
                                          end, self.cooldown_until)
        in_zone = reversal.extreme(f.get("loc")) is not None
        valid = False
        if end % intervals.ENTRY_INTERVAL == 0 and f.get("asof") == minute:
            self.trial_final = trial.final(end, now, f, self.tick, side, self.trial_risk, self.trial_setup)
            if self.use_trial:
                valid = self.trial_final and not self.trial_final["reason"] and not self.risk["paused"]
            else:
                valid = (self.setup and self.setup["start"] == end and
                         reversal.confirmed(f, side, self.risk, self.setup,
                                            threshold=v22.THRESHOLD))
        elif end % intervals.ENTRY_INTERVAL == 0:
            self.trial_final = None
        if not valid:
            side = method = None
        if side:
            try:
                with closing(self.connect()) as db:
                    if (intervals.reversal_blocked(db, side, end)
                            or intervals.daily_cap_reached(db, end)):
                        side = method = None
            except sqlite3.Error as exc:
                self.interval_error = str(exc)
                side = method = None
        if intervals.slot(end) == end:
            predicted, source = intervals.research(f, baseline, candidate, self.tick[1], reference)
            if predicted:
                reason = None if in_zone else ("stale" if f.get("loc") is None else "location")
                self.observation = (end, now, predicted, source, baseline, candidate,
                                    direction.VERSION, f.get("loc"), reason)
        if side and self.entry_preview and (end, side) == (self.entry_preview[0], self.entry_preview[2]):
            caution = f.get("reason", "stale")
            if method != "wave" and caution == "location":
                # The non-wave candidate passed the extreme-zone gate; only the
                # wave direction was away from its entry extreme.
                caution = None
            votes = f.get("votes")
            support = votes.count(1 if side == "up" else -1) if votes else f.get("count")
            self.interval_pending = (end, now, side, method, support, caution)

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
            second = int(at)
            now = received if received is not None else at
            if (intervals.slot(at)==second or second%intervals.ENTRY_INTERVAL==0 or
                    (second-intervals.DURATION)%intervals.ENTRY_INTERVAL==0):
                try:
                    with closing(self.connect()) as db, db:
                        pending = None if self.risk["paused"] else self.interval_pending
                        intervals.record(db, second, at, price, pending, self.observation)
                        reversal.mark(db, second, at, price)
                        risk = reversal.update_risk(db, at)
                        groups = v22.live_groups(db, self.calibration, intervals.next_entry(at))
                        meta = v22.calibration_meta(db, self.calibration)
                        other, stats = self.trial_risk, self.trial_state
                        if second % intervals.ENTRY_INTERVAL == 0 or (second-ROUND) % intervals.ENTRY_INTERVAL == 0:
                            with self._trial_writes(db):
                                trial.mark(db, second, at, price, self.trial_final, self.trial_risk["paused"])
                                trial_risk = reversal.update_risk(db, at, trial=True)
                                if (second-ROUND) % intervals.ENTRY_INTERVAL == 0:
                                    trial.freeze(db, at, self.history_ok)
                                stats = trial.report(db, now, self.history_ok)
                                other = trial_risk
                    self.risk, self.groups = risk, groups
                    self.v22_meta = meta
                    self.trial_risk, self.trial_state = other, stats
                    self.use_trial = stats["active"]
                    self.interval_cache = None
                    self.interval_error = None
                except sqlite3.Error as exc:
                    self.interval_error = str(exc)
            self._watch_pause(now)
            self._check_preview(now)
            end = intervals.next_capture(at)
            if end-at <= MAX_AGE:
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

    def _v22_state(self, strategy, setup, next_at, notice):
        """Live V22 probability-filter status for the dashboard and iOS."""
        latest = None
        if notice and setup and setup["start"] == next_at:
            latest = {
                k: setup[k]
                for k in ("start", "checked", "side", "cohort", "probability", "samples", "reason")
            }
        elif notice:
            latest = dict(start=next_at, checked=notice[1], samples=0, side=None,
                          cohort=None, probability=None, reason="location")
        meta = dict(self.v22_meta or {})
        meta.update(v22.quarter_window(next_at))
        calibration_ok = bool(meta.get("rows"))
        audit = v22.validation_summary()
        passed = bool(calibration_ok and audit and audit.get("passed"))
        return dict(
            version=v22.VERSION,
            active=calibration_ok,
            passed=passed,
            primary=v22.PRIMARY,
            threshold=v22.THRESHOLD,
            window_days=v22.ROLLING_DAYS,
            refit="quarter_start",
            method=(
                "原反转规则（不要求加速）· 每季初用过去 365 天标签重估先验 · p≥56.0% 放行"
                if calibration_ok
                else "先验校准不可用 · 仅使用实盘标签"
            ),
            calibration=meta,
            current={
                k: strategy.get(k)
                for k in ("side", "cohort", "probability", "samples", "reason", "paused", "streak", "left_zone")
            },
            latest=latest,
            validation=audit,
        )

    def state(self, now=None, minutes=1, compact=False):
        now = time.time() if now is None else now
        with self.lock:
            bucket = int(now)//ROUND
            if not self._review_cache or self._review_cache[0] != bucket:
                with closing(self.connect()) as db:
                    self._review_cache = bucket, self._review(db, now)
            review = self._review_cache[1]
            sequence = self._intervals(now).copy()
            monitor, scores = sequence.pop("monitor", None), sequence.pop("scores", None)
            entries_split = {k: sequence.pop(k, None) for k in ("live", "legacy")}
            live_from = sequence.pop("live_from", intervals.V22_LIVE_FROM)
            research_error = self.research_error
            risk, groups, setup = self.risk, self.groups, self.setup
            active, other = self.use_trial, self.trial_risk
            if active:
                setup = self.trial_setup
            latest = sequence["rows"][0] if sequence["rows"] else None
            expected = intervals.slot(now)
            next_at = intervals.next_entry(now)
            notice = self.entry_preview
            if not notice or notice[0]!=next_at or not 0 < next_at-now <= intervals.NOTICE:
                notice = None
            pending = self.interval_pending
            validation = dict(self.trial_state, error=self.trial_error)
            schedule = dict(sequence, validation=validation, next_at=next_at, slot=next_at-intervals.ENTRY_INTERVAL,
                            pending=pending[2] if pending and pending[0]==next_at else None,
                            preview=None,method=None,notice_at=notice[1] if notice and notice[2] else None,
                            error=self.interval_error,
                            current=latest if latest and latest["start"]<=now<latest["end"] else None)
            predictions = schedule["predictions"] = sequence["predictions"].copy()
            head = next(iter(predictions["rows"]), None)
            predictions["next_at"] = intervals.next_slot(now)
            predictions["current"] = head if head and head["start"] == expected else None
            if compact:
                schedule["rows"] = sequence["rows"][:12]
                schedule["timeline"] = sequence.get("timeline", [])[:12]
                predictions["rows"] = predictions["rows"][:12]
            tick = self.tick
            current = dict(self.current) if self.current else None
            minute = int(now)//60*60
            ref = self.minute_prices.get(minute)
            baseline = self._model_probability(minute+60)
            recent = {t:self.minute_prices[t] for t in range(minute-600, minute+1, 60) if t in self.minute_prices}
            error = self.error
        if current is not None and tick is not None:
            current["current"] = tick[1]
            current["current_at"] = tick[0]
            current["remaining"] = max(0.0, float(current["end"]) - now)
            current["elapsed"] = max(0.0, min(float(ROUND), now - float(current["start"])))
            current["fresh"] = not error and -1 <= now - tick[0] < FRESH and now < current["end"]
        stats = review["wave"]
        wave = self.spot.snapshot(now, self.macro(), 3 if stats["until"] > now else 0,
                                  minutes, limit=120 if compact else 180)
        strategy = schedule["strategy"] = reversal.evaluate(
            wave, risk, groups, threshold=v22.THRESHOLD, window_days=v22.ROLLING_DAYS
        )
        if active:
            strategy.update(trial.plan(wave, reversal.extreme(wave.get("loc")), other, self.trial_groups))
        if notice and setup and setup["start"] == next_at:
            # The preview and final check must quote the same frozen estimate.
            strategy.update({k: setup[k] for k in ("probability", "ev", "samples", "side", "cohort", "reason")})
        elif notice:
            strategy.update(probability=None, ev=None, samples=0, side=None, cohort=None, reason="location")
        if current and current.get("fresh"):
            if notice and notice[2] and wave.get("fresh"):
                side, method = intervals.eligible(wave, self._side(baseline), tick[1], ref,
                                                  next_at, stats["until"])
                if (side == notice[2] and setup and setup["start"] == next_at
                        and not risk["paused"] and
                        reversal.confirmed(wave, side, other if active else risk, setup,
                                           version=trial.VERSION if active else reversal.VERSION,
                                           threshold=None if active else v22.THRESHOLD)):
                    schedule.update(preview=side,method=method)
            candidate = direction.estimate(recent, minute, wave.get("direction_inputs"))
            predictions["preview"], predictions["method"] = intervals.research(
                wave, baseline, candidate, tick[1], ref)
        schedule["v22"] = self._v22_state(strategy, setup, next_at, notice)
        schedule["v22"].update(monitor=monitor, entries=dict(
                                   live=entries_split["live"], legacy=entries_split["legacy"],
                                   live_from=live_from),
                               recent=self.recent_audit, research=scores,
                               research_error=research_error,
                               prior_current=bool(self.research_prior and
                                   self.research_prior["quarter"] == v22.quarter_start(next_at)))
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
