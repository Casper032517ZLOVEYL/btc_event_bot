import json
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_paper import GatePaper, paper_order
from .gate_samples import GateSamples
from .gate_twap import MODEL_VERSION, PERIOD, GateHistory, stored
from .test_gate_walk_forward import sample


class GatePaperTest(unittest.TestCase):
    def test_wallet_sweeps_settled_excess_once_and_keeps_reserved_positions(self):
        first, second, third = (sample(i).quote for i in range(3))
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=first.start)
            with closing(history.connect()) as db, db:
                for event_id, quote, payout, outcome in (
                    ("1", first, "30", "Up"), ("2", second, "12", None), ("3", third, "15", None),
                ):
                    at = quote.start + PERIOD + 2 if outcome else None
                    db.execute("""INSERT INTO gate_public_rounds
                        (event_id,start,market_id,target,official_outcome,settled_at) VALUES (?,?,?,?,?,?)""",
                        (event_id, quote.start, event_id, stored(quote.target), outcome, at))
                    db.execute("INSERT INTO gate_paper_entries VALUES (?,?,?,?,?,?,?,?)",
                               (quote.start, event_id, quote.at, "up", "5", "0", payout, .6))
            paper.activate_wallets(third.at)
            paper = GatePaper(history, now=third.at)
            paper.activate_wallets(third.at + 1)
            status = paper.state(third.at + 1)
            self.assertEqual((status["cash"], status["equity"], status["funds"], status["total_equity"]),
                             (15, 25, 10, 35))
            self.assertEqual((status["stats"]["net"], status["topups"], status["pending"]), (25, 0, 2))
            self.assertEqual([(t["amount"], t["reason"]) for t in status["transfers"]], [(10, "opening")])
            second_at = third.at + 2
            third_at = third.start + PERIOD + 3
            with closing(history.connect()) as db, db:
                db.execute("UPDATE gate_public_rounds SET official_outcome='Up',settled_at=? WHERE event_id='2'",
                           (second_at,))
                paper.sweep(db, second_at)
                paper.sweep(db, second_at)
                db.execute("UPDATE gate_public_rounds SET official_outcome='Down',settled_at=? WHERE event_id='3'",
                           (third_at,))
                paper.sweep(db, third_at)
            status = paper.state(third_at)
            self.assertEqual((status["cash"], status["equity"], status["funds"], status["total_equity"]),
                             (20, 20, 17, 37))
            self.assertEqual(status["stats"]["net"], 27)
            self.assertEqual([(t["amount"], t["reason"]) for t in status["transfers"]],
                             [(7, "settlement"), (10, "opening")])

    def test_raise_requires_edge_depth_balance_and_known_market_conditions(self):
        def preview(size):
            return json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                               "sides": {side: {"asks": [["0.65", size]]} for side in ("up", "down")}})

        order, reason = paper_order(preview("100"), "up", 0.73, Decimal(10), "moving")
        self.assertEqual(order[0], 7)
        self.assertIsNone(reason)
        for payload, probability, balance, regime in (
            (preview("100"), 0.68, Decimal(10), "moving"),
            (preview("100"), 0.73, Decimal(9), "moving"),
            (preview("100"), 0.73, Decimal(10), "compressed"),
            (preview("100"), 0.73, Decimal(10), "unknown"),
            (preview("9"), 0.73, Decimal(10), "moving"),
        ):
            order, reason = paper_order(payload, "up", probability, balance, regime)
            self.assertEqual(order[0], 5)
            self.assertIsNone(reason)

    def test_base_entry_requires_more_than_one_point_over_fee_adjusted_breakeven(self):
        with patch("btc_event_bot.gate_paper.reprice_preview", return_value={"up": ("10", True)}):
            for probability in (0.49, 0.50, 0.51):
                order, reason = paper_order("{}", "up", probability, Decimal(5), "moving")
                self.assertIsNone(order)
                self.assertIn("含费保本胜率", reason)
            self.assertEqual(paper_order("{}", "up", 0.5101, Decimal(5), "moving"), ((Decimal(5), "10"), None))

    def test_waits_for_official_loss_then_records_one_visible_topup(self):
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {side: {"asks": [["0.50", "100"]]} for side in ("up", "down")}})
        first, second, third = (sample(i).quote for i in range(3))
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=first.start)
            with closing(history.connect()) as db, db:
                for event_id, quote in (("1", first), ("2", second), ("3", third)):
                    db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                               (event_id, quote.start, event_id, stored(quote.target)))
                report = {"version": MODEL_VERSION, "stages": {"middle": {"ready": True, "model_kind": "original",
                          "validation_end": first.start, "weights": [1, 0, 0, 0, 0, 0, 0]}}}
                db.execute("INSERT INTO report VALUES (1,?)", (json.dumps(report),))
                with patch("btc_event_bot.gate_paper.model_probability", return_value=0.60):
                    self.assertTrue(paper.record(db, "1", first, preview))
                    self.assertFalse(paper.record(db, "1", replace(first, at=first.at + 1), preview))
                    self.assertTrue(paper.record(db, "2", second, preview))
                    self.assertFalse(paper.record(db, "3", third, preview))
                    db.execute("UPDATE gate_public_rounds SET official_outcome='Down',settled_at=? WHERE event_id='1'",
                               (first.start + PERIOD + 2,))
                    self.assertFalse(paper.record(db, "3", third, preview))
                    db.execute("UPDATE gate_public_rounds SET official_outcome='Down',settled_at=? WHERE event_id='2'",
                               (second.start + PERIOD + 2,))
                    with patch("btc_event_bot.gate_paper.model_probability", return_value=0.50 + 0.009):
                        self.assertFalse(paper.record(db, "3", third, preview))
                    blocked = db.execute("SELECT reason FROM gate_paper_progress WHERE id=1").fetchone()
                    self.assertIn("含费保本胜率", blocked["reason"])
                    self.assertEqual(db.execute("SELECT count(*) FROM gate_paper_entries").fetchone()[0], 2)
                    self.assertTrue(paper.record(db, "3", third, preview))
                    self.assertFalse(paper.record(db, "3", replace(third, at=third.at + 1), preview))
            status = GatePaper(history, now=third.at).state(third.at + 2)
            self.assertEqual((status["entries"], status["pending"], status["cash"], status["equity"]), (3, 1, 5, 10))
            self.assertEqual((status["topups"], status["topup_count"], status["stats"]["net"]), (10, 1, -10))
            self.assertEqual(status["stats"]["drawdown_rate"], 1)
            self.assertEqual(status["recent"][0]["topup"], "10")
