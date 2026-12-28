"""Tests for the live V22 probability filter: rolling prior, p>=0.56 and risk flow."""

import json
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import binance_intervals as slots
from . import binance_reversal as rev
from . import binance_v22 as v22
from . import mobile_bridge
from .binance_contracts import BinanceContracts
from .test_binance_reversal import S, sample
from .test_binance_v22 import snap

ROOT = Path(__file__).parent


def model_with(rows, until, groups=None, **extra):
    return dict(
        version=rev.VERSION,
        until=until,
        groups=groups or {},
        rows=rows,
        policy=v22.VERSION,
        threshold=v22.THRESHOLD,
        window_days=v22.ROLLING_DAYS,
        **extra,
    )


def add_live(db, start, cohort, side, entry, settle, checked=None, settle_at=None):
    db.execute(
        """INSERT INTO interval_reversals
        (start, version, checked, side, cohort, reference, bid_share, samples, probability, ev, reason,
         entry, settle, settle_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            start, rev.VERSION, checked if checked is not None else start - 60, side, cohort, 100, 0.6,
            30, 0.56, -0.002, None, entry, settle,
            settle_at if settle_at is not None else start + 600.2,
        ),
    )


class RollingPrior(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(rev.SCHEMA)

    def test_rows_use_exact_365_day_window_and_embargo(self):
        start = S + 4500
        left = start - 365 * 86400
        cutoff = start - 1800
        rows = [
            [left - 1, "wide:up:3", 1],  # just outside the rolling window
            [left, "wide:up:3", 1],  # boundary is inclusive
            [cutoff - 601, "wide:up:3", 0],  # t+600 = cutoff-1, matured
            [cutoff - 600, "wide:up:3", 0],  # t+600 = cutoff, not matured
            [cutoff - 3000, "wide:down:3", 1],  # rule-rejected extremes still count
        ]
        groups = rev.history(
            self.db, model_with(rows, cutoff), cutoff, left=left, cutoff=cutoff
        )
        self.assertEqual(groups["wide:up:3"], [1, 2])
        self.assertEqual(groups["wide:down:3"], [1, 1])

    def test_v22_live_labels_use_only_900s_non_us_open_rows(self):
        start = S + 8 * 3600  # 2027-01-15 16:00 UTC, a 900s boundary
        left = start - 365 * 86400
        cutoff = start - 1800
        add_live(self.db, start - 2700, "wide:up:3", "up", 100, 99)  # 13:15 UTC, 900s, loss
        add_live(self.db, start - 2250, "wide:up:3", "up", 100, 101)  # 13:22:30, 450s only
        add_live(self.db, S + 6 * 3600 + 1800, "wide:up:3", "up", 100, 101)  # 14:30 UTC, US open
        rows = [[start - 50400, "wide:up:3", 1]]
        groups = rev.history(self.db, model_with(rows, 1), cutoff, left=left, cutoff=cutoff)
        self.assertEqual(groups["wide:up:3"], (1, 2))

    def test_live_rows_are_merged_only_after_until_and_before_cutoff(self):
        start = S + 4500
        left = start - 365 * 86400
        cutoff = start - 1800
        until = start - 5000
        # Too early for the maturity embargo; still inside the window.
        add_live(self.db, start - 1800, "wide:up:3", "up", 100, 101)
        # Matured and after the prior's until: included.
        add_live(self.db, start - 3600, "wide:up:3", "up", 100, 99)
        add_live(self.db, start - 2700, "wide:up:3", "up", 100, 101)
        # Before the prior's until: already represented by the calibration rows.
        add_live(self.db, start - 5400, "wide:up:3", "up", 100, 101)
        rows = [[start - 50400, "wide:up:3", 1], [start - 60300, "wide:up:3", 0]]
        groups = rev.history(self.db, model_with(rows, until), cutoff, left=left, cutoff=cutoff)
        # calibration 1/2 plus the two matured live rows after until (1 win / 2)
        self.assertEqual(groups["wide:up:3"], (2, 4))

    def test_threshold_accepts_p056_with_negative_ev_and_rejects_below(self):
        groups = {"wide:up:3": [18, 30]}  # (18+10)/(30+20) = 0.56
        d = rev.evaluate(snap(S - 60), {"paused": False, "streak": 0, "left_zone": False, "asof": 0},
                         groups, threshold=v22.THRESHOLD, window_days=v22.ROLLING_DAYS)
        self.assertIsNone(d["reason"])
        self.assertAlmostEqual(d["probability"], 0.56)
        self.assertLess(d["ev"], 0)
        self.assertEqual(d["threshold"], 0.56)
        self.assertEqual(d["window_days"], 365)
        low = rev.evaluate(snap(S - 60), {"paused": False}, {"wide:up:3": [17, 30]},
                           threshold=v22.THRESHOLD)
        self.assertEqual(low["reason"], "probability")
        # Legacy EV behaviour is untouched for old callers.
        old = rev.evaluate(snap(S - 60), {"paused": False}, groups)
        self.assertEqual(old["reason"], "ev")

    def test_confirmed_uses_probability_not_ev_when_threshold_given(self):
        start = S
        setup = dict(start=start, version=rev.VERSION, side="up", reason=None,
                     probability=0.56, ev=-0.002, reference=100)
        f = snap(start - 1)
        self.assertTrue(rev.confirmed(f, "up", {"paused": False}, setup, threshold=v22.THRESHOLD))
        self.assertFalse(rev.confirmed(f, "up", {"paused": False}, dict(setup, probability=0.5599),
                                       threshold=v22.THRESHOLD))
        # Legacy EV confirmation still rejects p=0.56 with negative EV.
        self.assertFalse(rev.confirmed(f, "up", {"paused": False}, setup))

    def test_calibration_file_is_timestamped_and_self_consistent(self):
        model = rev.load_calibration()
        self.assertEqual(model.get("policy"), v22.VERSION)
        self.assertEqual(model.get("threshold"), v22.THRESHOLD)
        self.assertEqual(model.get("window_days"), v22.ROLLING_DAYS)
        self.assertEqual(model.get("version"), rev.VERSION)
        rows = model["rows"]
        self.assertGreater(len(rows), 1000)
        self.assertEqual(len({t for t, _, _ in rows}), len(rows))
        self.assertTrue(all(model["start"] <= t < model["until"] for t, _, _ in rows))
        counts = {}
        for t, key, hit in rows:
            self.assertIn(hit, (0, 1))
            h, n = counts.get(key, (0, 0))
            counts[key] = (h + hit, n + 1)
        for key, (h, n) in counts.items():
            self.assertEqual(model["groups"][key], [h, n], key)
        self.assertEqual(model.get("last_label"), time.strftime("%Y-%m-%d", time.gmtime(model["until"] - 86400)))
        self.assertTrue(v22.validation_summary()["passed"])


class LiveV22Contract(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "btc.sqlite3"
        self.t = S
        # 18 wins / 30 labels = p 0.56 exactly, with negative EV.
        quarter = v22.quarter_start(self.t)
        base = quarter - 40000
        rows = [[base - i * 900, "wide:up:3", 1 if i < 18 else 0] for i in range(30)]
        self.model = model_with(rows, quarter - 86400, {"wide:up:3": [18, 30]})
        self.patch = patch.object(rev, "load_calibration", return_value=self.model)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def call(self, c, t, price=100, snapshot=None):
        with patch.object(c.spot, "snapshot", return_value=snapshot or snap(t)):
            c.observe(t, price)

    def test_p056_enters_live_ledger_and_is_frozen(self):
        c = BinanceContracts(self.path, now=self.t - 100)
        self.call(c, self.t - 60)
        row = c.setup
        self.assertEqual((row["side"], row["reason"], row["samples"]), ("up", None, 30))
        self.assertAlmostEqual(row["probability"], 0.56)
        self.assertEqual(c.entry_preview[2], "up")
        self.call(c, self.t - 1, 101)
        c.observe(self.t, 102)
        c.observe(self.t + 600, 103)
        state = c.state(self.t + 601)
        seq = state["sequence"]
        self.assertEqual([(r["start"], r["side"], r["hit"]) for r in seq["rows"]], [(self.t, "up", 1)])
        self.assertTrue(seq["v22"]["active"])
        self.assertTrue(seq["v22"]["passed"])
        self.assertEqual(seq["v22"]["threshold"], 0.56)
        self.assertEqual(seq["v22"]["window_days"], 365)
        self.assertEqual(seq["v22"]["calibration"]["rows"], 30)
        self.assertTrue(seq["v22"]["validation"]["passed"])
        entries = seq["v22"]["entries"]
        self.assertEqual((entries["live"]["samples"], entries["live"]["hits"],
                          entries["legacy"]["samples"]), (1, 1, 0))
        self.assertEqual(entries["live_from"], slots.V22_LIVE_FROM)
        json.dumps(state, allow_nan=False)
        # Restart: frozen preview/reason and the entry survive.
        c2 = BinanceContracts(self.path, now=self.t + 602)
        self.assertEqual(c2.state(self.t + 602)["sequence"]["rows"][0]["start"], self.t)
        self.assertEqual(c2.state(self.t + 602)["sequence"]["v22"]["threshold"], 0.56)

    def test_rolling_window_drops_old_labels_when_time_advances(self):
        c = BinanceContracts(self.path, now=self.t - 100)
        self.assertEqual(c.v22_meta["rows"], 30)
        # Simulate a restart 366 days later: every calibration row is outside the window.
        later = self.t + 750 * 86400
        with patch.object(rev, "load_calibration", return_value=self.model):
            c2 = BinanceContracts(self.path, now=later)
            groups = v22.live_groups(c2.connect(), self.model, slots.next_entry(later))
        self.assertEqual(groups.get("wide:up:3"), None)
        # A stale preview at the later date must not enter.
        c2.calibration = self.model
        with patch.object(c2.spot, "snapshot", return_value=snap(later - 60)):
            c2.observe(later - 60, 100)
        self.assertIsNone(c2.entry_preview[2])


class PhoneFullLedger(unittest.TestCase):
    def test_phone_walk_requests_non_compact_rows(self):
        self.assertEqual(mobile_bridge.upstream_route("/v1/walk"), "/api/gate/walk-forward?full=1")
        self.assertIsNone(mobile_bridge.upstream_route("/v1/walk?extra=1"))


if __name__ == "__main__":
    unittest.main()
