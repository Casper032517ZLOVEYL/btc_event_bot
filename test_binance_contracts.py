"""Tests for index-based Binance 10-minute event-contract research rounds."""
import unittest
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing

from . import binance_contracts as bc


S = 1800000000  # divisible by 600, UTC 10-minute boundary


class BinanceContractsTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "btc-index.sqlite3"

    def test_round_boundary_open_and_settlement_use_first_index_tick(self):
        c = bc.BinanceContracts(self.path, now=S)
        c.observe(S, 100.0)
        self.assertEqual(c.state(now=S + 10)["current"]["start"], S)
        c.observe(S + 599, 101.0)
        c.observe(S + 600, 102.0)
        rows = c.state(now=S + 601)["review"]["rows"]
        old = next(row for row in rows if row["start"] == S)
        self.assertEqual((old["entry"], old["entry_at"]), (100.0, float(S)))
        self.assertEqual((old["settle"], old["settle_at"]), (102.0, float(S + 600)))
        self.assertEqual(old["actual"], "up")
        self.assertEqual(c.state(now=S + 601)["current"]["start"], S + 600)
        self.assertEqual(c.state(now=S + 601)["current"]["entry"], 102.0)

    def test_state_exposes_remaining_progress_and_next_round(self):
        c = bc.BinanceContracts(self.path, now=S)
        empty = c.state(now=S + 1)
        self.assertIsNone(empty["current"])
        self.assertEqual(empty["next_start"], S + 600)
        c.observe(S, 100.0)
        state = c.state(now=S + 120)
        cur = state["current"]
        self.assertEqual(cur["remaining"], 480.0)
        self.assertEqual((cur["elapsed"], cur["current"]), (120.0, 100.0))
        self.assertFalse(cur["fresh"])  # no tick for 120s > FRESH; UI shows waiting
        self.assertTrue(c.state(now=S + 2)["current"]["fresh"])
        self.assertEqual(state["next_start"], S + 600)
        self.assertEqual(state["payout_ratio"], 0.8)
        self.assertFalse(state["official_api"])

    def test_tie_is_not_counted_as_hit_and_is_recorded(self):
        c = bc.BinanceContracts(self.path, now=S)
        c.observe(S, 100.0)
        c.observe(S + 600, 100.0)
        review = c.state(now=S + 601)["review"]
        self.assertEqual(review["ties"], 1)
        self.assertEqual(review["resolved"], 0)
        tie = next(row for row in review["rows"] if row["start"] == S)
        self.assertEqual(tie["actual"], "tie")
        self.assertIsNone(tie["model_hit"])

    def test_rounds_persist_and_unfinished_round_restores_on_restart(self):
        c = bc.BinanceContracts(self.path, now=S)
        c.observe(S, 100.0)
        restored = bc.BinanceContracts(self.path, now=S + 30)
        self.assertEqual(restored.state(now=S + 30)["current"]["start"], S)
        self.assertEqual(restored.state(now=S + 30)["current"]["entry"], 100.0)
        restored.observe(S + 600, 103.0)
        old = next(row for row in restored.state(now=S + 601)["review"]["rows"] if row["start"] == S)
        self.assertEqual(old["actual"], "up")

    def test_model_probability_uses_only_prices_through_decision_minute(self):
        c = bc.BinanceContracts(self.path, now=S)
        c.model = {"weights": [0.0] * 8}  # logistic(0) = 0.5, side None
        for i in range(12):
            c.minute_prices[S - 60 - i * 60] = 100.0 + i
        self.assertEqual(c._model_probability(S), 0.5)
        self.assertIsNone(c._side(c._model_probability(S)))
        # A later price must not change the decision probability.
        c.minute_prices[S] = 99999.0
        self.assertEqual(c._model_probability(S), 0.5)
        c.model = None
        self.assertIsNone(c._model_probability(S))

    def test_no_public_quote_api_is_claimed(self):
        state = bc.BinanceContracts(self.path, now=S).state(now=S)
        self.assertFalse(state["official_api"])
        self.assertEqual(state["payout_range"], [0.8, 0.85])
        self.assertIn("无公开 API", state["note"])

    def test_warmup_reads_legacy_binance_opens_without_touching_it(self):
        legacy = self.path.with_suffix(".binance.sqlite3")
        with closing(sqlite3.connect(legacy)) as db:
            db.execute("CREATE TABLE opens(t INTEGER PRIMARY KEY, price REAL NOT NULL)")
            db.executemany("INSERT INTO opens VALUES (?,?)",
                           [(S - 60 - i * 60, 100.0 + i) for i in range(12)])
            db.commit()
        c = bc.BinanceContracts(self.path, now=S)
        self.assertEqual(c.minute_prices[S - 60], 100.0)
        self.assertEqual(len(c.minute_prices), 12)


if __name__ == "__main__":
    unittest.main()
