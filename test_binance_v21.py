"""Deterministic tests for the bar audit, independent ledgers and locked transition."""

from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import unittest
from unittest.mock import patch

from . import binance_v21 as v, binance_reversal as r, binance_intervals as b
from .binance_contracts import BinanceContracts
from .test_binance_reversal import S, sample
from .validate_binance_v21 import groups, observations


def snap(t, sign=1, buys=None):
    f = sample(t, sign)
    f["direction_inputs"].update(slow=0.01 * sign, asof=int(t) // 60 * 60)
    f["bar"] = sign
    buys = buys or [0.5 + sign * 0.1] * 3
    f["book_history"] = [(t + i - len(buys) + 1, i + 1, x) for i, x in enumerate(buys)]
    f["depth"]["buy"] = buys[-1]
    return f


class V21(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 100)
        # Keep these tests focused on the isolated V21 shadow ledger: the live V22
        # prior is exercised in test_binance_v22 and must not open live entries here.
        self.c.calibration = {"until": 0, "groups": {}}
        self.c.trial_groups = {"wide:up:3": [80, 100], "wide:down:3": [80, 100]}
        self.c.groups = {}
        self.db = self.c.connect()
        self.addCleanup(self.db.close)
        self.risk = {"paused": False}

    def call(self, t, price=100, sign=1, **kwargs):
        with patch.object(self.c.spot, "snapshot", return_value=snap(t, sign, **kwargs)):
            self.c.observe(t, price)

    def test_calibration_disjoint_and_symmetric(self):
        key = "wide:up:3"
        self.assertEqual(v.estimate({key: [19, 19]}, key), (None, None))
        self.assertEqual(v.estimate({key: [27, 40]}, key), r.estimate(27, 40))
        p, _ = v.estimate({key: [27, 40], "wide:down:3": [300, 500], "narrow:up:3": [0, 50]}, key)
        self.assertAlmostEqual(p, (37 + 40 * 310 / 520) / 100)
        self.assertEqual(v.load_prior(0), {})
        for sign in (-1, 1):
            f = snap(S, sign)
            side = "up" if sign > 0 else "down"
            f["direction_inputs"]["slow"] = 0.4 * sign
            f["reversal"]["ema_turn"] = 0
            self.assertIsNone(r.classify(f, side)[1])
            self.assertEqual(v.classify(f, side)[1], "acceleration")
            f["reversal"]["ema_turn"] = sign
            self.assertIsNone(v.classify(f, side)[1])
            f["reversal"]["regime"] = "narrow"
            self.assertEqual(v.classify(f, side)[1], "narrow")

    def test_exact_boundary_no_lookahead_and_gap(self):
        bars = {t: (t, 100, 101, 90, 100, 1, 10, 5) for t in range(S - 241 * 60, S + 600, 60)}
        prices = {t: 100 + t - S for t in range(S, S + 601, 60)}
        a = list(observations(bars, prices, S, S + 900, Counter()))
        self.assertEqual(len(a), 1)
        bars[S - 60] = None
        self.assertEqual(list(observations(bars, prices, S, S + 900, Counter())), a)
        self.assertEqual(groups(a, 0, S + 600, False), {})
        self.assertEqual(sum(n for _, n in groups(a, 0, S + 601, False).values()), 1)
        del prices[S + 60]
        self.assertFalse(list(observations(bars, prices, S, S + 900, Counter())))

    def test_pricing_and_frozen_ev_survive_restart(self):
        self.call(S - 60)
        self.assertIsNone(self.c.entry_preview[2])
        self.assertEqual(self.c.state(S - 59)["sequence"]["preview"], None)
        first = v.get_preview(self.db, S)
        self.assertIsNone(first["reason"])
        self.c = BinanceContracts(self.path, now=S - 50)
        self.c.trial_groups = {}
        self.call(S - 1, 101)
        self.c.observe(S + 0.1, 102)
        self.c.observe(S + 0.3, 90)
        self.c.observe(S + 600.1, 103)
        self.c.observe(S + 600.5, 30)
        last = v.get_preview(self.db, S)
        self.assertEqual((last["entry"], last["settle"], last["entered"]), (102, 103, 1))
        self.assertEqual(last["probability"], first["probability"])
        self.assertLess(last["final_book"], S)
        for compact in (True, False):
            q = self.c.state(S + 601, compact=compact)["sequence"]
            self.assertEqual(q["rows"], [])
            self.assertEqual(q["validation"]["candidate"]["hits"], 1)
            self.assertFalse(q["validation"]["active"])
            self.assertEqual(len(q["predictions"]["rows"]), 1)
            json.dumps(q, allow_nan=False)

    def test_shadow_write_error_cannot_erase_forecasts_entries_or_settlements(self):
        self.c.calibration = {"until": S - 86400, "groups": {"wide:up:3": [80, 100]}}
        self.c.groups = {"wide:up:3": [80, 100]}
        with patch.object(b, "eligible", return_value=("up", "votes")):
            with patch.object(v, "report", side_effect=sqlite3.OperationalError("trial write failed")):
                self.call(S - 60)
                self.assertIn("trial write failed", self.c.trial_error)
                self.assertIsNone(v.get_preview(self.db, S))
                self.assertEqual(self.c.entry_preview[2], "up")
            self.call(S - 1, 101)
            with patch.object(v, "mark", side_effect=sqlite3.OperationalError("trial mark failed")):
                self.c.observe(S, 102)
                self.c.observe(S + 600, 103)
                self.assertIn("trial mark failed", self.c.trial_error)
        for table in ("interval_calls", "interval_predictions"):
            self.assertEqual(
                tuple(self.db.execute(f"SELECT entry,settle FROM {table} WHERE start=?", (S,)).fetchone()),
                (102, 103),
            )

    def test_missing_and_tied_entries_do_not_inflate_accuracy(self):
        self.trial_entry(S)
        self.db.execute("UPDATE v21_checks SET settle=entry WHERE start=?", (S,))
        self.trial_entry(S + 900)
        self.db.execute("UPDATE v21_checks SET settle=NULL,settle_at=NULL WHERE start=?", (S + 900,))
        stats = v.comparison(self.db, S + 1600)
        self.assertEqual(stats["candidate"]["samples"], 0)
        self.assertEqual(stats["missing"], 1)
        self.assertFalse(stats["checks"]["data"])
        self.assertFalse(stats["checks"]["accuracy"])

    def test_latest_invalidates_first_depth_and_wrong_way_index(self):
        self.call(S - 60)
        self.call(S - 3, 101)
        self.assertIsNone(self.c.trial_final["reason"])
        self.call(S - 2, 99)
        self.assertEqual(self.c.trial_final["reason"], "fallback")
        self.call(S - 1, 101, buys=[0.4, 0.4, 0.6])
        self.c.observe(S, 101)
        self.c.observe(S + 600, 105)
        last = v.get_preview(self.db, S)
        self.assertEqual((last["entered"], last["final_reason"], last["settle"]), (0, "depth", 105))
        self.assertEqual(v.report(self.db, S + 601, True)["candidate"]["samples"], 0)

    def test_no_future_book_cross_slot_or_duplicate_depth(self):
        self.call(S - 60)
        setup = v.get_preview(self.db, S)
        f = snap(S - 1)

        def check():
            return v.final(S, S - 1, f, (S - 1, 100), "up", self.risk, setup)

        self.assertIsNone(check()["reason"])
        f["book_history"] = [(S - i, 1, 0.6) for i in (3, 2, 1)]
        self.assertEqual(check()["reason"], "depth")
        f["book_at"] = S - 0.5
        self.assertIsNone(check())
        setup["start"] = S + 450
        self.assertIsNone(check())
        self.c.observe(S, 101)
        self.assertEqual(v.get_preview(self.db, S)["final_reason"], "missing")

    def test_half_minute_snapshot_targets_same_slot(self):
        self.c.tick = (S + 449, 100)
        with patch.object(self.c.spot, "snapshot", return_value=snap(S + 449)):
            q = self.c.research_snapshot(S + 449)
            self.assertEqual(q["target"]["start"], S + 450)
            self.assertIsNone(self.c.research_snapshot(S + 450))
            self.assertIsNone(self.c.research_snapshot(S + 448))

    def trial_entry(self, t, win=True):
        row = v.preview(self.db, t, t - 60, snap(t - 60), 100, "up", self.risk, self.c.trial_groups)
        last = v.final(t, t - 1, snap(t - 1), (t - 1, 100), "up", self.risk, row)
        v.mark(self.db, t, t, 100, last, False)
        v.mark(self.db, t + 600, t + 600, 101 if win else 99, None, False)

    def test_trial_loss_streak_never_pauses_production(self):
        for i in range(3):
            self.trial_entry(S + i * 900, False)
        self.assertTrue(r.update_risk(self.db, S + 2400, trial=True)["paused"])
        self.assertFalse(r.update_risk(self.db, S + 2400)["paused"])
        self.assertTrue(r.update_risk(self.db, S + 2460, (S + 2460, 0.5), trial=True)["left_zone"])
        self.assertFalse(r.update_risk(self.db, S + 2520, (S + 2520, 0.1), trial=True)["paused"])

    def test_pause_opposite_and_daily_cap(self):
        self.trial_entry(S)
        self.assertFalse(v.allowed(self.db, S + 450, "down"))
        self.assertTrue(v.allowed(self.db, S + 450, "up"))
        first, _ = b.day_bounds(S)
        first = b.next_entry(first - 1)
        for i in range(25):
            self.trial_entry(first + i * 900)
        self.assertFalse(v.allowed(self.db, first + 25 * 900, "up"))

    def test_cost_loss_and_drawdown_are_not_hit_rate(self):
        self.assertEqual(v.metrics([1, 0, 0, 1, None])["drawdown"], 2.02)
        self.assertFalse(v.compare(v.metrics([1, 0]), v.metrics([1, 1, 1, 0, 0]))["loss"])
        self.assertFalse(all(v.compare(v.metrics([]), v.metrics([])).values()))
        self.assertFalse(v.history_passed())

    def test_first_cohort_and_successful_simulation_transition_only(self):
        for i in range(200):
            t = S + i * 5400
            self.trial_entry(t, i % 10 != 0)
            self.db.execute(
                "INSERT INTO interval_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    t,
                    t - 1,
                    "up",
                    "votes",
                    6,
                    None,
                    100,
                    t,
                    101 if i % 10 != 0 and i % 5 != 0 else 99,
                    t + 600,
                ),
            )
        v.freeze(self.db, t + 599, True)
        self.assertFalse(v.report(self.db, t + 599, True)["completed"])
        v.freeze(self.db, t + 601, True)
        self.assertFalse(v.report(self.db, t + 601, False)["active"])
        self.assertTrue(v.report(self.db, t + 601, True)["active"])
        self.trial_entry(t + 5400, False)
        self.assertEqual(v.report(self.db, t + 6100, True)["candidate"]["hits"], 180)
        self.db.commit()
        with patch.object(v, "history_passed", return_value=True):
            self.c = BinanceContracts(self.path, now=t + 7000)
            self.assertTrue(self.c.use_trial)
            self.c.trial_groups = {"wide:up:3": [80, 100]}
            self.c.groups = {}
            u = b.next_entry(t + 7000)
            with patch.object(b, "eligible", return_value=("up", "votes")):
                self.call(u - 60)
                self.call(u - 1, 101)
            self.c.observe(u, 101)
            self.assertEqual(self.c.state(u + 1)["sequence"]["rows"][0]["start"], u)
