import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace

from .gate_congestion import congestion_reader, skip_congested
from .gate_twap import MODEL_VERSION, Quote, Sample, filter_entry_scores, gate_decision
from .signals import TARGET
from .test_gate_twap import START, VALUES


class GateCongestionTest(unittest.TestCase):
    def test_only_recent_visible_quotes_can_confirm_a_narrow_range(self):
        quote = Quote.parse({**VALUES, "remaining": "200"}, "manual", START + 100)
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE gate_public_quotes(at INTEGER, twap TEXT)")
            db.executemany("INSERT INTO gate_public_quotes VALUES (?, ?)",
                           [(START + 60, "47620"), (START + 75, "47623"),
                            (START + 90, "47620"), (START + 101, "48000")])
            classify = congestion_reader(db)
            self.assertEqual(classify(quote), "compressed")
            db.execute("UPDATE gate_public_quotes SET twap = '47700' WHERE at = ?", (START + 75,))
            self.assertEqual(classify(quote), "moving")
            db.execute("DELETE FROM gate_public_quotes WHERE at = ?", (START + 75,))
            self.assertEqual(classify(quote), "unknown")

    def test_excludes_only_weak_compressed_entries_in_live_gate_and_research(self):
        quote = Quote.parse({**VALUES, "remaining": "200"}, "manual", START + 100)
        stage = {"ready": True, "validation_end": START, "weights": [.16, 0, 0, 0, 0, 0, 0],
                 "directions": {"up": {"qualified": True, "cutoff": .5, "price_cap": .6}}}
        report = {"version": MODEL_VERSION, "target": TARGET, "stages": {"middle": stage}}
        for state, expected in (("compressed", "observe"), ("unknown", "signal"), ("moving", "signal")):
            self.assertEqual(gate_decision(report, quote, START + 100, congestion=state)["status"], expected)

        sample = Sample(quote, quote.features(), "up", START + 305, "compressed")
        weak, strong = (quote, .54, "up"), (quote, .65, "up")
        self.assertEqual(filter_entry_scores([sample, sample, replace(sample, congestion="unknown")],
                                             [weak, strong, weak]), [strong, weak])
        self.assertTrue(skip_congested("compressed", .45))
        self.assertTrue(skip_congested("compressed", .55))
