import unittest
from dataclasses import replace
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_entry_forward import enroll
from .gate_paper import GatePaper
from .gate_samples import GateSamples
from .gate_review import review_stage
from .gate_twap import GateHistory
from .gate_wallet import WalletTape
from .market import TWAP_SOURCE
from .test_gate_twap import START
from .test_gate_walk_forward import sample


def event(price, *, target=50000, accepting=True):
    # A TWAP-only event without any binary asks.
    return {
        "id": "123",
        "slug": f"btc-updown-5m-{START}",
        "end_date": START + 300,
        "start_time": "2026-12-07 16:00:00",
        "closed": False,
        "price_type": "TWAP",
        "recurring_interval_info": {"interval": "5m", "is_twap_source": True},
        "markets": [
            {
                "id": "456",
                "resolution_source": TWAP_SOURCE,
                "outcomes": ["Up", "Down"],
                "closed": False,
                "accepting_orders": accepting,
                "price_to_beat": target,
                "crypto_current_price": price,
            }
        ],
    }


class WalletTapeTest(unittest.TestCase):
    def setUp(self):
        self.tape = WalletTape()

    def tick(self, t, price, **kwargs):
        self.tape.observe(event(price, **kwargs), START + t - 0.1, START + t)
        return self.tape.state(START + t)

    def rising(self, end=90):
        for t in range(end - 32, end + 1):
            result = self.tick(t, 50000 + t)
        return result

    def test_turns_and_first_observation(self):
        first = self.rising()
        self.assertEqual((first["direction"], first["change15"], first["change30"]), ("up", 15, 30))
        self.assertEqual(self.tick(91, 50091)["since"], first["since"])
        self.assertIsNone(self.tick(92, 50002)["direction"])
        for t in range(93, 126):
            state = self.tick(t, 50000 - t)
        self.assertEqual((state["direction"], state["gap"]), ("down", -125))
        self.assertIsNone(self.tick(126, 50000)["direction"])

    def test_market_hours_and_client_expiry(self):
        self.assertIsNone(self.rising(59)["direction"])
        self.assertIsNone(self.tape.state(START + 60)["direction"])
        self.assertEqual(self.tick(60, 50060)["direction"], "up")
        self.assertEqual(self.rising(239)["direction"], "up")
        self.assertIsNone(self.tape.state(START + 240)["direction"])
        self.assertNotIn("price", self.tape.state(START + 245))
        self.assertNotIn("event_id", self.tape.state(START + 300))

    def test_quote_gaps_bad_ticks_and_reordered_responses(self):
        self.rising()
        self.tape.observe(event(1234), START + 86, START + 91)
        self.assertEqual(self.tape.state(START + 91)["price"], 50090)
        self.assertNotIn("price", self.tape.state(START + 96))
        self.assertIsNone(self.tick(97, 50097)["change30"])
        self.assertNotIn("price", self.tick(98, "NaN"))
        self.tape.observe(event(49999), START + 99, START + 108)
        self.assertNotIn("price", self.tape.state(START + 108))
        self.rising(150)
        self.assertIsNone(self.tick(151, 50200, target=50020)["direction"])
        self.rising(210)
        self.assertIsNone(self.tick(211, 50211, accepting=False)["direction"])

    def test_independent_of_binary_asks_and_preview_replay(self):
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "test.sqlite3")
            collector = GateSamples(history, on_live_quote=self.tape.observe)
            with patch.object(collector, "active_id", return_value="123"), patch(
                "btc_event_bot.gate_samples.time.time", return_value=START + 62
            ), patch("btc_event_bot.gate_samples.fetch_data", return_value=event("49998.783")):
                collector.poll_quote()
            collector.ingest({"events": [event(55000)]}, now=START + 63)
            self.assertEqual(self.tape.state(START + 63)["gap"], -1.217)
            with self.assertRaises(ValueError):
                self.tape.observe(dict(event(50000), price_type="INDEX"), START + 64, START + 65)

    def test_review_cache_reuses_identical_fits_and_honors_label_corrections(self):
        samples = [sample(i) for i in range(65)]
        fits = {}
        original = review_stage(samples, cache=fits)
        with patch("btc_event_bot.gate_review.fit", side_effect=AssertionError("unnecessary refit")):
            self.assertEqual(original, review_stage(samples, cache=fits))
        samples[0] = replace(samples[0], actual="down")
        self.assertEqual(review_stage(samples, cache=fits), review_stage(samples))

    def test_wallet_stays_frozen_after_restart(self):
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "test.sqlite3")
            GateSamples(history)
            q = sample(0).quote
            paper = GatePaper(history, now=q.start)
            paper.pause(q.start + 2)
            paper = GatePaper(history, now=q.start + 300)
            paper.pause(q.start + 301)
            paper.activate_wallets(q.start + 303)
            paper.use_calibrated_policy(q.start + 304)
            with closing(history.connect()) as db, db:
                self.assertFalse(paper.record(db, "123", q, "{}"))
                with self.assertRaises(ValueError):
                    enroll(db, q.start + 305)
                db.execute(
                    """INSERT INTO gate_paper_entries(start,event_id,at,side,cost,topup,payout,probability)
                                VALUES(1,'123',2,'up','5','0','8',.75)"""
                )
                for table in (
                    "gate_paper_entries",
                    "gate_paper_policy_changes",
                    "gate_paper_wallet_transfers",
                ):
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
            state = paper.state(q.start + 900)
            self.assertEqual(
                (state["paused_at"], state["checked_at"], state["missing_previews"]),
                (q.start + 2, q.start + 2, 0),
            )
