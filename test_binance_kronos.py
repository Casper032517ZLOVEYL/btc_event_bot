"""Deterministic tests for the Kronos research shadow (no model/network needed)."""

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from . import binance_kronos_shadow as k
from .validate_binance_v22 import timestamp

S = 1800000000  # 2027-01-15 08:00 UTC, a 600s boundary


def klines(start, now):
    """513 closed 1m spot bars ending at start-120, plus a forming bar to drop."""
    rows = []
    for t in range(start - 120 - 512 * 60, start - 120 + 1, 60):
        rows.append([
            t * 1000, "100", "101", "99", "100.5", "10", (t + 59) * 1000,
            "1000", 100, "5", "500", "0",
        ])
    forming = start - 60
    rows.append([forming * 1000, "999", "999", "999", "999", "1", (forming + 59) * 1000,
                 "1", 1, "1", "1", "0"])
    return rows


class FakePredictor:
    device = "cpu"

    def __init__(self, up=3, total=5):
        self.up, self.total = up, total

    def predict_batch(self, dfs, xs, ys, **kwargs):
        out = []
        for i in range(len(dfs)):
            up = i < self.up
            close = [100.0] * 11
            close[-1] = 101.0 if up else 99.0
            out.append(pd.DataFrame({"close": close}))
        return out


class KronosParsing(unittest.TestCase):
    def test_forming_bar_is_dropped_and_bad_rows_ignored(self):
        rows = klines(S, S - 35)
        bars = k.parse_klines(rows, S - 35)
        self.assertEqual(bars[S - 120][4], 100.5)
        self.assertNotIn(S - 60, bars)  # not closed yet at S-35
        self.assertNotIn(S - 120 - 513 * 60, bars)  # outside the 513 bars sent
        bad = [["bad", "1", "2", "3", "4", "5", "6", "7"], [1, "0", "0", "0", "0", "0", "0", "0"]]
        self.assertEqual(k.parse_klines(bad, S), {})


class KronosShadowLifecycle(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "btc.sqlite3"
        self.calls = root.with_suffix(".binance-contracts.sqlite3")
        with sqlite3.connect(self.calls) as db:
            db.execute(
                "CREATE TABLE rounds(start INTEGER PRIMARY KEY, entry REAL, entry_at REAL, settle REAL, settle_at REAL, actual TEXT)"
            )
            db.execute("INSERT INTO rounds VALUES (?,?,?,?,?,?)", (S, 100, S + 0.2, 101, S + 600.2, "up"))
        self.rows = klines(S, S - 35)
        self.shadow = k.KronosShadow(
            root, now=S - 100, fetcher=lambda: self.rows, predictor=FakePredictor(up=3)
        )

    def test_tick_records_probability_and_reconciles_outcome(self):
        self.assertTrue(self.shadow.tick(S - 35))
        with sqlite3.connect(self.shadow.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM kronos_predictions WHERE start=?", (S,)).fetchone()
        self.assertIsNotNone(row)
        self.assertAlmostEqual(row["up_probability"], 0.6)
        self.assertEqual((row["side"], row["samples"]), ("up", 5))
        self.assertIsNone(row["actual"])
        self.assertEqual(row["last_bar"], S - 120)
        # Outside the capture window nothing is fabricated.
        self.assertFalse(self.shadow.tick(S + 100))
        state = self.shadow.state(now=S - 10)
        self.assertEqual((state["samples"], state["pending"], state["total"]), (0, 1, 1))
        self.assertFalse(state["release"])
        self.assertTrue(state["shadow_only"])
        # Outcome is mirrored only from the index rounds ledger.
        self.shadow.sync(now=S + 601)
        state = self.shadow.state(now=S + 602)
        self.assertEqual((state["samples"], state["hits"], state["accuracy"]), (1, 1, 1.0))
        self.assertEqual(state["latest"]["actual"], "up")
        self.assertEqual(state["brier"], (0.6 - 1.0) ** 2)
        self.assertFalse(state["ready"])  # 1 sample, never auto-release

    def test_tie_and_missing_round_are_not_scored(self):
        self.assertTrue(self.shadow.tick(S - 35))
        with sqlite3.connect(self.calls) as db:
            db.execute("UPDATE rounds SET actual='tie', settle=entry, settle_at=?", (S + 600.2,))
        self.shadow.sync(now=S + 601)
        state = self.shadow.state(now=S + 602)
        self.assertEqual((state["samples"], state["ties"], state["pending"]), (0, 1, 0))
        self.assertFalse(state["ready"])

    def test_state_schema_is_json_safe(self):
        import json

        self.assertTrue(self.shadow.tick(S - 35))
        state = self.shadow.state(now=S - 10)
        json.dumps(state, allow_nan=False)
        self.assertEqual(state["version"], k.VERSION)
        self.assertIn("note", state)


if __name__ == "__main__":
    unittest.main()
