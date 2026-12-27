"""No trading or network. Check archive cutoffs, preview timing and score isolation."""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import binance_v22 as v22, binance_v23 as v
from . import validate_binance_v23 as audit
from .binance_contracts import BinanceContracts
from .test_binance_v22 import snap
from .test_binance_reversal import S


class Candidate(unittest.TestCase):
    def test_paths_match_both_sides(self):
        for side, sign in (("down", -1), ("up", 1)):
            f = snap(S, sign)
            self.assertEqual(v.classify(f, side), (f"wide:{side}:3:turn", None))
            f.update(bar_position=0.5 + 0.2 * sign, atr=4)
            f["reversal"]["change"] = -sign
            self.assertEqual(v.classify(f, side), (f"wide:{side}:wick", None))
            for field, value in (
                ("regime", "uptrend"),
                ("change", -1.1 * sign),
                ("volume", 0.9),
                ("boll", 0),
                ("flow", 0),
                ("kdj_turn", 0),
                ("macd_turn", 0),
            ):
                with patch.dict(f["reversal"], {field: value}):
                    self.assertIsNone(v.classify(f, side)[0])
            for position in (None, 0.5 - 0.01 * sign, -1, 2):
                self.assertIsNone(v.classify(dict(f, bar_position=position), side)[0])

    def test_zero_stress_ev_is_rejected(self):
        # (24+10)/(40+20) = 17/30, exactly break-even under the stress cost.
        for h, n, reason in [(19, 19, "samples"), (18, 30, "stress"), (24, 40, "stress"), (25, 40, None)]:
            self.assertEqual(v.estimate({"k": [h, n]}, "k")[-1], reason)

    def test_disjoint_before_labels_and_embargo(self):
        q = v22.quarter_start(S)
        first = q - 365 * 86400

        def row(t, hit):
            return audit.Label(t, "base", True, "tech", hit)

        rows = [
            row(first - 60, 1),
            row(first, None),
            row(first + 60, 1),
            row(first + 600, 0),
            row(q - 2460, 1),
            row(q - 2400, 1),
            row(q, 1),
        ]
        self.assertEqual(audit.train(rows, q)[1], {"tech": [1, 2]})
        self.assertEqual(audit.train([row(q - 2400, 1)], q)[1], {})
        self.assertEqual(audit.train([row(q - 2460, 0)], q)[1], {"tech": [0, 1]})

    def test_next_file_only_supplies_required_index_opens(self):
        def monthly(roots, kind, label, counts):
            if kind == "spot":
                yield 0, (0,)
            elif label == "today":
                yield 0, 10
            else:
                yield 60, 11
                yield 600, 13
                yield 660, 14

        with patch.object(audit, "monthly", monthly), patch.object(
            audit, "targets", return_value=[]
        ) as targets:
            audit.part(([], "today", None, "tomorrow", 0, 60))
            self.assertEqual(targets.call_args.args[1], {0: 10, 60: 11, 600: 13})
            self.assertEqual(targets.call_args.args[0], [(0,)])

    def test_reference_remains_independent_of_candidate_mask(self):
        q = audit.timestamp("2026-01-01")
        # Deliberately omit the base signal from the challenger mask.
        rows = [
            audit.Label(q, "base", True, None, 1),
            audit.Label(q + 900, "base", True, "same", 0),
            audit.Label(q + 1800, "other", False, "wick", 1),
        ]
        with patch.object(
            audit, "train", return_value=({"base": [30, 40]}, {"same": [25, 40], "wick": [30, 40]})
        ):
            a = audit.audit(rows, 2026, 2027)
        self.assertEqual((a["v22"]["samples"], a["v22"]["hits"]), (2, 1))
        self.assertEqual((a["v23"]["samples"], a["v23"]["hits"]), (2, 1))
        self.assertEqual(a["brier_pairs"], 1)
        self.assertEqual(a["attribution"]["retained"]["hits"], 0)
        self.assertEqual(a["attribution"]["added"]["hits"], 1)
        self.assertEqual(a["attribution"]["removed"]["hits"], 1)

    def test_failure_and_no_sample_are_not_promotion(self):
        prior, recent = v.load_files()
        self.assertFalse(recent["passed"])
        self.assertEqual(recent["candidate"]["samples"], 0)
        self.assertIsNone(recent["candidate"]["accuracy"])
        self.assertEqual(recent["baseline"]["hits"], 53)
        self.assertEqual(prior["cutoff"], prior["quarter"] - 1800)
        self.assertFalse(any(v.estimate(prior["groups"], k)[-1] is None for k in prior["groups"]))


class Preview(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 100)
        self.c.calibration = {"until": S - 86400, "groups": {"wide:up:3": [32, 40]}}
        self.c.research_prior = dict(quarter=v22.quarter_start(S), groups={"wide:up:3:turn": [20, 40]})
        self.db = self.c.connect()
        self.addCleanup(self.db.close)

    def tick(self, t, f, price=100):
        with patch.object(self.c.spot, "snapshot", return_value=f):
            self.c.observe(t, price)

    def test_spot_completes_preview_during_original_window_only(self):
        self.tick(S - 61, snap(S - 61))
        with patch.object(self.c.spot, "snapshot", return_value=snap(S - 60)):
            self.c.capture(S - 59.9)
        self.assertIsNone(self.c.entry_preview)
        self.tick(S - 59.8, snap(S - 61))
        self.assertIsNone(self.c.entry_preview)
        with patch.object(self.c.spot, "snapshot", return_value=snap(S - 59.5)):
            self.c.capture(S - 59.4)
        before = self.c.entry_preview
        self.assertEqual(before[:3], (S, S - 59.4, "up"))
        self.tick(S - 58, snap(S - 58, -1))
        self.assertEqual(self.c.entry_preview, before)
        self.assertEqual(BinanceContracts(self.path, now=S - 58).entry_preview, before)
        self.assertEqual(v.scores(self.db, S)["seen"], 1)
        self.tick(S + 390, dict(snap(S + 390), fresh=False))
        with patch.object(self.c.spot, "snapshot", return_value=snap(S + 393)):
            self.c.capture(S + 393)
        self.assertEqual(v.scores(self.db, S + 400)["seen"], 1)

    def test_no_extreme_stays_frozen_until_entry(self):
        self.tick(S - 60, dict(snap(S - 60), loc=0.5))
        with patch.object(self.c.spot, "snapshot", return_value=snap(S - 30)):
            state = self.c.state(S - 30)["sequence"]
        self.assertEqual(state["strategy"]["reason"], "location")
        self.assertEqual(state["v22"]["latest"]["reason"], "location")
        self.assertIsNone(state["preview"])

    def test_failed_experiment_cannot_block_existing_strategy(self):
        self.tick(S - 60, snap(S - 60))
        row = self.db.execute("SELECT * FROM v23_observations").fetchone()
        self.assertEqual(row["reason"], "stress")
        self.tick(S - 1, snap(S - 1))
        self.c.observe(S, 100)
        self.c.observe(S + 600, 101)
        self.assertEqual(v.scores(self.db, S + 599)["paired"], 0)
        r = v.scores(self.db, S + 601)
        self.assertEqual(r["paired"], 1)
        self.assertEqual(r["brier"], [0.09, 0.25])
        m = v.diagnostics(self.db, S + 601)
        self.assertEqual((m["entered"], m["results"]["hits"]), (1, 1))
        self.db.execute("UPDATE v21_checks SET entry_at=NULL")
        self.assertEqual(v.scores(self.db, S + 601)["paired"], 0)

    def test_unapproved_recovery_never_opens_an_entry(self):
        f = snap(S - 60)
        f.update(atr=1, bar_position=0.8)
        f["reversal"]["change"] = -0.1
        self.c.research_prior["groups"]["wide:up:wick"] = [39, 40]
        self.tick(S - 60, f)
        self.assertIsNone(self.c.entry_preview[2])
        self.tick(S - 1, snap(S - 1))
        self.c.observe(S, 100)
        self.c.observe(S + 600, 101)
        self.assertEqual(self.db.execute("SELECT count(*) FROM interval_calls").fetchone()[0], 0)
        self.assertEqual(v.scores(self.db, S + 601)["paired"], 0)
        self.assertEqual(v.diagnostics(self.db, S + 601)["confirmation"], 1)

    def test_research_fault_rolls_back_only_observation(self):
        with patch.object(v, "observe", side_effect=sqlite3.OperationalError("failed")):
            self.tick(S - 60, snap(S - 60))
        self.assertEqual(self.c.entry_preview[2], "up")
        self.assertIsNotNone(self.c.research_error)
        self.assertIsNone(self.c.trial_error)
        self.assertEqual(v.scores(self.db, S)["seen"], 0)

    def test_expired_prior_and_missing_snapshot_are_not_misses(self):
        self.c.research_prior["quarter"] -= 86400
        self.tick(S - 60, snap(S - 60))
        row = self.db.execute("SELECT * FROM v23_observations").fetchone()
        self.assertEqual(row["reason"], "expired")
        self.assertIsNone(row["probability"])
        with patch.object(v, "MONITOR_FROM", S):
            m = v.diagnostics(self.db, S + 451)
            self.assertEqual((m["expected"], m["observed"], m["missed"], m["unfilled"]), (2, 1, 1, 1))
            self.assertEqual(m["results"]["samples"], 0)
            self.assertIsNone(m["results"]["accuracy"])
