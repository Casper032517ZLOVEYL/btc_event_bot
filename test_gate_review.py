import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from .gate_review import GateReview, opening_comparison, review_stage
from .gate_twap import Quote, Sample
from .test_gate_twap import START, VALUES


class ReviewStageTest(unittest.TestCase):
    def test_state_is_explicitly_not_ready_before_first_snapshot(self):
        review = GateReview(object())
        state = review.state("middle", 1)
        self.assertFalse(state["ready"])
        self.assertIsNone(state["error"])
        self.assertEqual(state["rows"], [])

    def test_review_snapshot_cache_restores_ready_state_after_restart(self):
        with TemporaryDirectory() as temp:
            history = SimpleNamespace(path=Path(temp) / "btc-index.gate.sqlite3")
            review = GateReview(history)
            self.assertFalse(review.loaded)
            review._save_cache()
            restored = GateReview(history)
            self.assertTrue(restored.loaded)
            self.assertTrue(restored.cached)
            state = restored.state("middle", 1)
            self.assertTrue(state["ready"])
            self.assertTrue(state["cached"])

    def test_review_snapshot_cache_ignores_corrupt_file(self):
        with TemporaryDirectory() as temp:
            history = SimpleNamespace(path=Path(temp) / "btc-index.gate.sqlite3")
            history.path.with_suffix(".review-cache.json").write_text("{not json")
            review = GateReview(history)
            self.assertFalse(review.loaded)
            self.assertFalse(review.cached)

    def test_opening_checkpoint_pairs_the_first_valid_quote_and_separates_future_rounds(self):
        def quote_row(start, elapsed, market_up, actual="up"):
            return {"start": start, "at": start + elapsed, "target": "50000", "twap": "50000", "cost": "5",
                    "up_payout": "7" if market_up else "12", "down_payout": "12" if market_up else "7",
                    "source": "gate-preview", "up_available": True, "down_available": True,
                    "official_outcome": actual, "settled_at": start + 305 if actual else None}

        past, future, pending = START, START + 300, START + 600
        rows = [quote_row(past, 7, False), quote_row(past, 44, False),
                quote_row(past, 45, True), quote_row(past, 50, False),
                quote_row(future, 9, True), quote_row(future, 55, True),
                quote_row(pending, 9, True, None), quote_row(pending, 47, True, None)]
        predictions = [
            {"start": row["start"], "at": row["at"], "method": "model", "actual": row["official_outcome"],
             "prediction": "down"} for row in (rows[0], rows[4], rows[6])
        ]
        report = opening_comparison(rows, predictions, trial_start=future)
        self.assertEqual(report["history"], {"eligible": 1, "samples": 1, "first_model": 0,
                                             "first_market": 0, "late_market": 1})
        self.assertEqual(report["trial"], {"eligible": 1, "samples": 0, "first_model": 0,
                                           "first_market": 0, "late_market": 0})

    def test_prediction_only_uses_earlier_confirmed_labels_and_pending_is_not_a_miss(self):
        first = Quote.parse(VALUES, "manual", START + 5)
        second = Quote(START + 300, START + 304, first.target, first.twap, first.cost,
                       first.up_payout, first.down_payout, first.source)
        third = Quote(START + 600, START + 604, first.target, first.twap, first.cost,
                      first.up_payout, first.down_payout, first.source)
        samples = [Sample(first, (1,), "down", second.at), Sample(second, (1,), "up", third.at - 1),
                   Sample(third, (1,), None, None)]
        with patch("btc_event_bot.gate_review.WARMUP", 2):
            result = review_stage(samples)
        pending, newer, older = result["rows"]
        self.assertEqual((older["method"], newer["method"], pending["method"]), ("market", "market", "model"))
        self.assertIsNone(pending["hit"])
        self.assertEqual(result["totals"]["market"], {"hits": 1, "samples": 2})
        self.assertEqual(result["totals"]["model"], {"hits": 0, "samples": 0})
