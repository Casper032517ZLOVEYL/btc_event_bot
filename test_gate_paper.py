import json
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_paper import ENTRY_POLICY, GatePaper, check_opening_book, paper_order, train_entry_model
from .gate_samples import GateSamples
from .gate_twap import PERIOD, GateHistory, stored
from .test_gate_walk_forward import sample


class GatePaperTest(unittest.TestCase):
    def test_wallet_sweeps_settled_excess_once_and_keeps_reserved_positions(self):
        first, second, third = (sample(i).quote for i in range(3))
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=first.start)
            opening = paper.state(first.start)
            self.assertEqual((opening["stake"], opening["cash"], opening["funds"], opening["entries"]), (25, 25, 0, 0))
            with closing(history.connect()) as db, db:
                for event_id, quote, payout, outcome in (
                    ("1", first, "30", "Up"), ("2", second, "12", None), ("3", third, "15", None),
                ):
                    at = quote.start + PERIOD + 2 if outcome else None
                    db.execute("""INSERT INTO gate_public_rounds
                        (event_id,start,market_id,target,official_outcome,settled_at) VALUES (?,?,?,?,?,?)""",
                        (event_id, quote.start, event_id, stored(quote.target), outcome, at))
                    db.execute("""INSERT INTO gate_paper_entries
                               (start,event_id,at,side,cost,topup,payout,probability) VALUES (?,?,?,?,?,?,?,?)""",
                               (quote.start, event_id, quote.at, "up", "5", "0", payout, .6))
            paper.activate_wallets(third.at)
            paper = GatePaper(history, now=third.at)
            paper.activate_wallets(third.at + 1)
            status = paper.state(third.at + 1)
            self.assertEqual((status["cash"], status["equity"], status["funds"], status["total_equity"]),
                             (15, 25, 25, 50))
            self.assertEqual((status["stats"]["net"], status["topups"], status["pending"]), (25, 0, 2))
            self.assertEqual([(t["amount"], t["reason"]) for t in status["transfers"]], [(25, "opening")])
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
                             (20, 20, 32, 52))
            self.assertEqual(status["stats"]["net"], 27)
            self.assertAlmostEqual(status["stats"]["drawdown_rate"], 5 / 57)
            self.assertEqual([(t["amount"], t["reason"]) for t in status["transfers"]],
                             [(7, "settlement"), (25, "opening")])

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

    def test_training_uses_only_official_results_available_before_quote_time(self):
        rows = [sample(i) for i in range(40)]
        last_confirmed = rows[-1].settled_at
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            with closing(history.connect()) as db, db:
                for i, row in enumerate(rows):
                    quote = row.quote
                    event_id = str(i + 1)
                    db.execute("""INSERT INTO gate_public_rounds
                        (event_id,start,market_id,target,official_outcome,settled_at) VALUES (?,?,?,?,?,?)""",
                               (event_id, quote.start, event_id, stored(quote.target),
                                row.actual.title(), row.settled_at))
                    history.record_preview(db, quote)
                    history.record_official_outcome(db, quote.start, quote.target, row.actual, row.settled_at)
                self.assertIsNone(train_entry_model(db, last_confirmed))
                self.assertEqual(train_entry_model(db, last_confirmed + 1)[0], last_confirmed)

    def test_rejects_lower_probability_then_rechecks_next_quote(self):
        quote = replace(sample(0).quote, up_payout=Decimal("7.14"), down_payout=Decimal("15.15"))
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {"up": {"asks": [["0.70", "100"]]},
                                        "down": {"asks": [["0.33", "100"]]}}})
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=quote.start)
            paper._model = quote.start, (0,)
            with closing(history.connect()) as db, db:
                db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                           ("1", quote.start, "1", stored(quote.target)))
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.55):
                    self.assertFalse(paper.record(db, "1", quote, preview))
                later = replace(quote, at=quote.at + 5)
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.85), \
                     patch("btc_event_bot.gate_paper.time.time_ns", return_value=later.at * 10**9 + 123456789):
                    self.assertTrue(paper.record(db, "1", later, preview))
                entry = db.execute("SELECT side,at,triggered_at_ms,entry_policy FROM gate_paper_entries").fetchone()
                self.assertEqual(tuple(entry), ("up", later.at, later.at * 1000 + 123, ENTRY_POLICY))

    def test_opening_book_missing_asks_and_pair_boundary(self):
        for invalid in ("{}", "null", "invalid", '{"sides":{"up":{"asks":[]}}}'):
            self.assertIsNotNone(check_opening_book(invalid))

        def book(price):
            return json.dumps({"sides": {"up": {"asks": [["0.45", "10"]]},
                                         "down": {"asks": [[price, "10"]]}}})
        self.assertIsNone(check_opening_book(book("0.55")))
        self.assertIsNone(check_opening_book(book("0.56")))
        for invalid in ("0.54", "-1", "NaN", "bad"):
            self.assertIsNotNone(check_opening_book(book(invalid)))

    def test_compressed_or_crossed_book_does_not_move_money(self):
        q = replace(sample(0).quote, twap=Decimal("50000"), up_payout=Decimal(10), down_payout=Decimal(10))
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {side: {"asks": [["0.50", "100"]]} for side in ("up", "down")}})
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=q.start)
            paper._model = q.start, (0,)
            with closing(history.connect()) as db, db:
                db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                           ("1", q.start, "1", stored(q.target)))
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.6), \
                     patch("btc_event_bot.gate_paper.congestion_reader", return_value=lambda _: "compressed"):
                    self.assertFalse(paper.record(db, "1", q, preview))
                    self.assertIn("波幅小", db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0])
                    self.assertFalse(paper.record(db, "1", q, preview.replace("0.50", "0.48")))
                    self.assertIn("卖一价", db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0])
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.5):
                    self.assertFalse(paper.record(db, "1", q, preview))
                    self.assertIn("各 50%", db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0])
            state = paper.state(q.at)
            self.assertEqual((state["entries"], state["cash"], state["transfers"]), (0, 25, []))

    def test_strong_twap_trend_blocks_countertrend_even_when_payout_passes(self):
        quote = replace(sample(0).quote, target=Decimal("46696.67"), twap=Decimal("46783.24"),
                        up_payout=Decimal("5.95"), down_payout=Decimal("52.22"))
        preview = json.dumps({"version": 1, "fee_coefficient": "0.07", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {"up": {"asks": [["0.83", "1000"]]},
                                        "down": {"asks": [["0.09", "1000"]]}}})
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            paper = GatePaper(history, now=quote.start)
            paper._model = quote.start, (0,)
            with closing(history.connect()) as db, db:
                db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                           ("1", quote.start, "1", stored(quote.target)))
                for offset, price in ((60, "46710"), (45, "46730"), (30, "46749"), (15, "46766")):
                    db.execute("""INSERT INTO gate_public_quotes (event_id,at,stage,twap,up_ask,down_ask)
                        VALUES ('1',?,'middle',?,'0.83','0.09')""", (quote.at - offset, price))
                self.assertIsNone(paper_order(preview, "down", .111, Decimal(25), "away")[0])
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.88):
                    self.assertFalse(paper.record(db, "1", quote, preview))
                self.assertIn("卖一价", db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0])
                balanced = replace(quote, up_payout=Decimal("9.66"), down_payout=Decimal("9.66"))
                preview = preview.replace("0.83", "0.50").replace("0.09", "0.50")
                self.assertIsNotNone(paper_order(preview, "down", .6, Decimal(25), "away")[0])
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.30):
                    self.assertFalse(paper.record(db, "1", balanced, preview))
                reason = db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0]
                self.assertIn("看跌 跳过", reason)
                self.assertIn("明显上行", reason)

    def test_waits_for_official_loss_then_records_one_visible_topup(self):
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {side: {"asks": [["0.50", "100"]]} for side in ("up", "down")}})
        first, second, third = (sample(i).quote for i in range(3))
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            with closing(history.connect()) as db, db:
                db.execute("CREATE TABLE gate_paper_run (id INTEGER PRIMARY KEY, enabled_at INTEGER NOT NULL)")
                db.execute("INSERT INTO gate_paper_run VALUES (1,?)", (first.start,))
            paper = GatePaper(history, now=first.start)
            self.assertEqual(paper.state(first.start)["stake"], 10)
            with closing(history.connect()) as db, db:
                for event_id, quote in (("1", first), ("2", second), ("3", third)):
                    db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                               (event_id, quote.start, event_id, stored(quote.target)))
                paper._model = first.start, (0,)
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.70):
                    self.assertTrue(paper.record(db, "1", first, preview))
                    self.assertFalse(paper.record(db, "1", replace(first, at=first.at + 1), preview))
                    self.assertTrue(paper.record(db, "2", second, preview))
                    self.assertFalse(paper.record(db, "3", third, preview))
                    db.execute("UPDATE gate_public_rounds SET official_outcome='Down',settled_at=? WHERE event_id='1'",
                               (first.start + PERIOD + 2,))
                    self.assertFalse(paper.record(db, "3", third, preview))
                    db.execute("UPDATE gate_public_rounds SET official_outcome='Down',settled_at=? WHERE event_id='2'",
                               (second.start + PERIOD + 2,))
                    with patch("btc_event_bot.gate_paper.model_probability", return_value=.515):
                        self.assertFalse(paper.record(db, "3", third, preview))
                    blocked = db.execute("SELECT reason FROM gate_paper_progress WHERE id=1").fetchone()
                    self.assertIn("含费保本", blocked["reason"])
                    self.assertEqual(db.execute("SELECT count(*) FROM gate_paper_entries").fetchone()[0], 2)
                    self.assertTrue(paper.record(db, "3", replace(third, at=third.at + 1), preview))
                    raw, estimate = db.execute("SELECT probability,entry_probability FROM gate_paper_entries WHERE event_id='3'").fetchone()
                    self.assertEqual(raw, .70)
                    self.assertAlmostEqual(estimate, .60)
                    self.assertFalse(paper.record(db, "3", replace(third, at=third.at + 1), preview))
            status = GatePaper(history, now=third.at).state(third.at + 2)
            self.assertEqual((status["entries"], status["pending"], status["cash"], status["equity"]), (3, 1, 5, 10))
            self.assertEqual((status["topups"], status["topup_count"], status["stats"]["net"]), (10, 1, -10))
            self.assertEqual(status["stats"]["drawdown_rate"], 1)
            self.assertEqual(status["recent"][0]["topup"], "10")

    def test_opening_uses_profit_before_external_topup_and_preserves_transfer_history(self):
        quote = replace(sample(0).quote, up_payout=Decimal(10), down_payout=Decimal(10))
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {side: {"asks": [["0.5", "100"]]} for side in ("up", "down")}})
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            with closing(history.connect()) as db, db:
                db.execute("""CREATE TABLE gate_paper_wallet_transfers (
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, amount TEXT NOT NULL,
                    reason TEXT NOT NULL CHECK (reason IN ('opening','settlement')))""")
                db.execute("INSERT INTO gate_paper_wallet_transfers VALUES (1,?,'23','settlement')",
                           (quote.at - 1,))
            paper = GatePaper(history, now=quote.start)
            paper._model = quote.start, (0,)
            with closing(history.connect()) as db, db:
                db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                           ("1", quote.start, "1", stored(quote.target)))
                with patch("btc_event_bot.gate_paper.model_probability", return_value=.60):
                    self.assertTrue(paper.record(db, "1", quote, preview))
                    self.assertFalse(paper.record(db, "1", quote, preview))
            state = GatePaper(history).state(quote.at)
            self.assertEqual((state["cash"], state["funds"], state["total_equity"], state["topups"]), (0, 20, 25, 0))
            self.assertEqual([(row["amount"], row["reason"]) for row in state["transfers"]],
                             [(-3, "profit_topup"), (23, "settlement")])

    def test_hedges_once_after_reversal_and_settles_both_legs_as_one_round(self):
        initial = replace(sample(0).quote, twap=Decimal("50035"), up_payout=Decimal(10), down_payout=Decimal(10))
        flipped = replace(initial, at=initial.at + 10, twap=Decimal("49960"))
        preview = json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                              "sides": {side: {"asks": [["0.5", "100"]]} for side in ("up", "down")}})
        for outcome, hit in (("Up", 1), ("Down", 0)):
            with self.subTest(outcome=outcome), TemporaryDirectory() as directory:
                history = GateHistory(Path(directory) / "gate.sqlite3")
                GateSamples(history)
                paper = GatePaper(history, now=initial.start)
                paper._model = initial.start, (0,)
                profit = 0 if hit else 16
                with closing(history.connect()) as db, db:
                    if profit:
                        db.execute("""INSERT INTO gate_paper_wallet_transfers (at,amount,reason)
                            VALUES (?,?,'settlement')""", (initial.at - 1, str(profit)))
                    db.execute("INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES (?,?,?,?)",
                               ("1", initial.start, "1", stored(initial.target)))
                    db.execute("""INSERT INTO gate_public_quotes (event_id,at,stage,twap,up_ask,down_ask)
                        VALUES ('1',?,'middle',?,'0.5','0.5')""", (initial.at, stored(initial.twap)))
                    with patch("btc_event_bot.gate_paper.model_probability", return_value=.60):
                        self.assertTrue(paper.record(db, "1", initial, preview))
                        self.assertFalse(paper.record(db, "1", flipped, preview))
                    with patch("btc_event_bot.gate_paper.model_probability", return_value=.30):
                        self.assertFalse(paper.record(db, "1", replace(flipped, twap=initial.twap), preview))
                        with patch("btc_event_bot.gate_paper.reprice_preview", return_value={"down": ("9.99", True)}):
                            self.assertFalse(paper.record(db, "1", flipped, preview))
                            reason = db.execute("SELECT reason FROM gate_paper_progress").fetchone()[0]
                            self.assertIn("-0.01 USDT", reason)
                        db.execute("UPDATE gate_paper_entries SET payout='9.99' WHERE event_id='1'")
                        with patch("btc_event_bot.gate_paper.reprice_preview", return_value={"down": ("11", True)}):
                            self.assertFalse(paper.record(db, "1", flipped, preview))
                        db.execute("UPDATE gate_paper_entries SET payout='10' WHERE event_id='1'")
                        with patch("btc_event_bot.gate_paper.reprice_preview", return_value={"down": ("10", False)}):
                            self.assertFalse(paper.record(db, "1", flipped, preview))
                        self.assertEqual(db.execute("""SELECT COUNT(*) FROM gate_paper_wallet_transfers
                            WHERE reason='profit_topup'""").fetchone()[0], 0)
                        self.assertTrue(paper.record(db, "1", flipped, preview))
                        self.assertFalse(paper.record(db, "1", replace(flipped, at=flipped.at + 1), preview))
                pending = GatePaper(history).state(flipped.at + 1)
                self.assertEqual((pending["entries"], pending["hedges"], pending["pending"],
                                  pending["total_equity"], pending["topups"]), (1, 1, 1, 25, 0))
                self.assertEqual(pending["cash"], 15 if hit else 0)
                self.assertEqual(pending["funds"], 0 if hit else 15)
                if profit:
                    self.assertEqual((pending["transfers"][0]["reason"], pending["transfers"][0]["amount"]),
                                     ("profit_topup", -1))
                self.assertEqual(pending["recent"][0]["hedge"]["side"], "down")
                settled_at = initial.start + PERIOD + 2
                with closing(history.connect()) as db, db:
                    db.execute("UPDATE gate_public_rounds SET official_outcome=?,settled_at=? WHERE event_id='1'",
                               (outcome, settled_at))
                    paper.sweep(db, settled_at)
                settled = paper.state(settled_at)
                self.assertEqual((settled["pending"], settled["cash"], settled["funds"]),
                                 (0, 25, 0) if hit else (0, 10, 15))
                self.assertEqual((settled["stats"]["trades"], settled["stats"]["hits"], settled["stats"]["net"]),
                                 (1, hit, 0))
                self.assertEqual(settled["recent"][0]["hedge"]["net"], -5 if hit else 5)
